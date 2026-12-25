@file:OptIn(neton.core.annotations.InternalNetonApi::class)

package contract

import kotlin.time.Duration.Companion.milliseconds
import kotlinx.coroutines.*
import kotlinx.serialization.json.Json
import logic.moneyDeliveryOf
import neton.application.Neton
import neton.core.config.*
import neton.database.adapter.sqlx.SqlxDatabase
import neton.database.api.DbContext
import neton.database.config.DatabaseConfig
import neton.database.config.DatabaseDriver
import neton.durable.*
import neton.http.client.*
import neton.http.http
import neton.routing.get
import neton.routing.post
import neton.routing.routing

// Keep each line in one native write so the async logger cannot split the marker and newline.
private fun diagnostic(message: String) = print("PAYMENT_DIAG $message\n")

internal abstract class Releases : ExternalConfigSource {
    val rejected = CompletableDeferred<Unit>()
    abstract suspend fun publish(expected: String, next: String)
    abstract suspend fun addresses(): List<IpAddress>
    abstract suspend fun register()
    abstract suspend fun unregister()
}

internal fun releaseFiles(release: String) = mapOf(
        "window.conf" to "acceptSeconds = " + if (release == "second") 60 else 120,
        "delivery.conf" to "retentionSeconds = " + when (release) {
            "first" -> 600
            "bad" -> 30
            else -> 900
        })

private val scope = OutboxScope("payments", "local", "payment")
private val writer = OutboxWriter("outbox-fixture", getEnv("WRITER_GENERATION")?.toLong() ?: 1L)
private val routes = listOf(OutboxFanOutTarget("history.record", "history"), OutboxFanOutTarget("history.count", "history"))

fun main(args: Array<String>) {
    if (args.firstOrNull() == "export") return exportPayment(args.getOrNull(1) == "--file")
    if (args.firstOrNull() == "docs") return servePayment(args.drop(1).toTypedArray())
    if (args.singleOrNull() in setOf("capacity", "restored")) {
        runBlocking {
            SqlxDatabase.withIsolatedContext(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("DB")!!)) {
                val event = Delivered("RED_PACKET", 1, "101")
                if (args.single() == "capacity") exerciseCapacity(it, OutboxRetention(it, writer), event)
                else verifyRestored(it, event)
            }
        }
        return
    }
    withReleases { runPayment(args, it) }
}

private fun runPayment(args: Array<String>, releases: Releases) {
    val port = getEnv("PORT")!!.toInt()
    lateinit var logic: PaymentQueries
    lateinit var configs: ConfigRegistry
    val handlers = EventHandlers(scope, "history")
    val db = SqlxDatabase.initialize(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("DB")!!))
    suspend fun status(kind: String, id: Long): String {
        val (state, message) = moneyDeliveryOf(db, kind, id)
        return Json.encodeToString(DeliveryStatus.serializer(), DeliveryStatus(state, message))
    }
    Neton.run(args) {
        bind(DbContext::class, db)
        bind(EventHandlers::class, handlers)
        configs(DeliveryPolicySpec, WindowSpec) {
            val valid = it.get<DeliveryPolicy>().retentionSeconds >= it.get<Window>().acceptSeconds
            if (!valid) releases.rejected.complete(Unit)
            require(valid)
        }
        externalConfig(releases, setOf("delivery.conf", "window.conf"), 100, 100) {}
        serviceClients {
            val addresses = ServiceAddressSource(releases::addresses)
            val endpoint = service("payment", "http://payment.test:$port", addresses,
                OutboundAddressPolicy(setOf(port), setOf("payment.test"), listOf(IpNetwork.parse("127.0.0.1/32"))),
                directory = ServiceAddressDirectory(addresses, 50.milliseconds, retryDelay = 50.milliseconds),
                maxAttempts = 2, identity = { "Bearer fixture" })
            bind(Payment(endpoint))
        }
        http { this.port = port }
        onStart { logic = get<PaymentQueries>(); configs = get<ConfigRegistry>() }
        routing {
            get("/red-packet/{id}") { ctx ->
                ctx.response.text(status("RED_PACKET", ctx.request.pathParam("id")!!.toLong()))
            }
            get("/transfer/{id}") { ctx ->
                ctx.response.text(status("MONEY_TRANSFER", ctx.request.pathParam("id")!!.toLong()))
            }
            get("/lookup/{kind}") { ctx ->
                check(ctx.request.header("Authorization") == "Bearer fixture")
                val (state, _) = moneyDeliveryOf(db, ctx.request.pathParam("kind")!!, ctx.request.queryParam("id")!!.toLong())
                ctx.response.text(Json.encodeToString(kotlinx.serialization.serializer<String>(), state))
            }
            post("/status") { ctx ->
                val event = Json.decodeFromString(Delivered.serializer(), ctx.request.text())
                ctx.response.text("[" + status(event.kind, event.id) + "]")
            }
            get("/ready") { it.response.text("ready") }
            post("/verify") { ctx ->
                val pinned = configs.snapshot()
                releases.publish("first", "bad")
                withTimeout(5000) { releases.rejected.await() }
                check(logic.policy.snapshot().release == "first")
                diagnostic("config_rejected active=${logic.policy.snapshot().release}")
                releases.publish("bad", "second")
                withTimeout(5000) { while (logic.policy.snapshot().release != "second") delay(20) }
                check(logic.policy.current().retentionSeconds == 900L && logic.window.current().acceptSeconds == 60L)
                check(pinned.get<DeliveryPolicy>().retentionSeconds == 600L && pinned.get<Window>().acceptSeconds == 120L)
                val api = logic.payment
                check(runCatching { api.packet(1) }.exceptionOrNull() is ServiceAddressesUnavailable)
                diagnostic("discovery_empty target=payment active=${logic.policy.snapshot().release}")
                releases.register()
                withTimeout(5000) {
                    while (true) {
                        try {
                            check(api.packet(1) == DeliveryStatus("PROCESSING", null))
                            break
                        } catch (_: ServiceAddressesUnavailable) { delay(20) }
                    }
                }
                diagnostic("discovery_recovered target=payment active=${logic.policy.snapshot().release}")
                check(api.transfer(2) == DeliveryStatus("PROCESSING", null))
                check(api.lookup("RED_PACKET", 1) == "PROCESSING")
                check(api.missing() == null)
                val receipts = listOf(Delivered("RED_PACKET", 1, "101"), Delivered("MONEY_TRANSFER", 2, "102"))
                SqlxDatabase.withIsolatedContext(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("INBOX")!!)) {
                    verify(db, it, receipts, pinned, handlers)
                }
                check(api.packet(1) == DeliveryStatus("DELIVERED", "101"))
                check(api.transfer(2) == DeliveryStatus("DELIVERED", "102"))
                check(api.status(receipts.last()) == listOf(api.transfer(2)))
                releases.unregister()
                check(releases.addresses().isEmpty())
                ctx.response.text("PASS")
            }
        }
    }
}

private class Abort : Exception()

private suspend fun verify(db: DbContext, target: DbContext, receipts: List<Delivered>,
    pinned: ExternalConfigSnapshot, handlers: EventHandlers) = coroutineScope {
    val events = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes,
        pinned.get<Window>().acceptSeconds, pinned.get<DeliveryPolicy>().retentionSeconds))
    suspend fun publish(event: Delivered, abort: Boolean) = db.transaction(events) {
        val key = event.kind + "-" + event.id
        // Simulate a worker confirming an IM receipt. Never send a second card.
        val updated = execute("""
            UPDATE finance_money_message_notification_outbox SET status=1, server_message_id=:message
            WHERE ref_type=:kind AND ref_id=:id AND status=0
        """.trimIndent(), mapOf("kind" to event.kind, "id" to event.id, "message" to event.messageId.toLong()))
        check(updated == 1L)
        check(moneyDeliveryOf(this, event.kind, event.id) == ("DELIVERED" to event.messageId))
        val operation = events.publish(key, event)
        if (abort) throw Abort()
        operation
    }
    val first = receipts.first()
    val key = first.kind + "-" + first.id
    check(runCatching { events.publish(key, first) }.isFailure)
    check(runCatching { publish(first, true) }.exceptionOrNull() is Abort)
    check(db.fetchAll("SELECT 1 FROM nd_outbox").isEmpty())
    check(moneyDeliveryOf(db, first.kind, first.id) == ("PROCESSING" to null))
    val id = publish(first, false)
    val children = mutableMapOf<String, String>()
    suspend fun observe(state: String) {
        val rows = db.fetchAll("""SELECT operation_id::text AS child, target_id, delivery_state FROM nd_outbox
            WHERE fanout_invocation_id=CAST(:id AS uuid) ORDER BY target_id""", mapOf("id" to id))
        check(rows.map { it.string("target_id") } == routes.map { it.targetId }.sorted())
        for (row in rows) {
            check(row.string("delivery_state") == state)
            val subscription = row.string("target_id")
            val operation = row.string("child")
            check(children.getOrPut(subscription) { operation } == operation)
            diagnostic("$state invocation=$id operation=$operation target=$subscription pinned=${pinned.release}")
        }
    }
    observe("READY")
    check(children.values.toSet().size == 2)
    val changed = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes.take(1), 60, 900))
    val retries = List(4) { async { db.transaction(changed) { changed.publish(key, first) } } }
    check(retries.awaitAll().all { it == id })
    check(runCatching {
        db.transaction(changed) { changed.publish(key, first.copy(messageId = "other")) }
    }.exceptionOrNull() is SubmissionConflict)
    publish(receipts.last(), false)
    val checks = DurableEvents(db, scope, writer, EventRoute(DeliveryCheckedEvent, routes.take(1)))
    db.transaction(checks) { checks.publish("checked-1", DeliveryChecked(first.id)) }
    val receiver = OutboxEventReceiver(target)
    val handler = handlers.transport(receiver)
    val broken = EventHandlers(scope, "history").apply {
        for (route in routes) register(route.targetId) {
            on(DeliveredEvent) { tx, value ->
                HistoryStore().insert(tx, value)
                throw Abort()
            }
            on(DeliveryCheckedEvent) { tx, value ->
                tx.execute("INSERT INTO delivery_checks VALUES (:id)", mapOf("id" to value.id))
                throw Abort()
            }
        }
    }.transport(receiver)
    val transport = OutboxTransport { event ->
        check(runCatching { handler.deliver(event.copy(schemaVersion = 2)) }.exceptionOrNull() is IllegalArgumentException)
        check(runCatching { handler.deliver(event.copy(payload = "{}")) }.exceptionOrNull() is DeliveryConflict)
        check(runCatching { broken.deliver(event) }.exceptionOrNull() is Abort)
        if (event.identity.target == "history.count") {
            check(runCatching { handler.deliver(event.copy(operationType = DeliveryCheckedEvent.name)) }
                .exceptionOrNull() is IllegalArgumentException)
        }
        val receipt = checkNotNull(handler.deliver(event))
        check(receipt == handler.deliver(event))
        receipt
    }
    val worker = launch { OutboxDispatcher(db, writer, transport, concurrency = 2).run() }
    try {
        withTimeout(10000) {
            while (db.fetchAll("SELECT 1 FROM nd_outbox WHERE delivery_state='HANDED_OFF'").size != 5) delay(50)
        }
        observe("HANDED_OFF")
        check(target.fetchAll("SELECT ref_id FROM delivery_checks").single().long("ref_id") == first.id)
        println("PASS class subscriptions: two contracts, two targets, transactional rollback and duplicate receipts")
        val rows = target.fetchAll("SELECT * FROM history ORDER BY ref_id")
        check(rows.map { Delivered(it.string("kind"), it.long("ref_id"), it.string("message")) } == receipts)
        check(target.fetchAll("SELECT kind FROM counts").map { it.string("kind") }.sorted() == receipts.map { it.kind }.sorted())
    } finally { worker.cancelAndJoin() }
    verifyRetention(db, handler, first)
}

/** Five unexpired entries already exist. Only one additional payload is admitted. */
private suspend fun verifyRetention(db: DbContext, handler: OutboxTransport, event: Delivered) = coroutineScope {
    val events = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes.take(1), 5, 5), maxActive = 6)
    val key = "compact-me"
    val id = db.transaction(events) { events.publish(key, event.copy(id = 3)) }
    check(db.transaction(events) { events.publish(key, event.copy(id = 3)) } == id)
    check(runCatching {
        db.transaction(events) {
            execute("INSERT INTO outbox_fixture_business VALUES ('full')")
            events.publish("after-full", event.copy(id = 4))
        }
    }.exceptionOrNull() is OutboxAdmissionRejected)
    check(db.fetchAll("SELECT 1 FROM outbox_fixture_business").isEmpty())
    val worker = launch { OutboxDispatcher(db, writer, handler, concurrency = 1).run() }
    try {
        withTimeout(4000) {
            while (db.fetchAll("SELECT 1 FROM nd_outbox WHERE delivery_state='HANDED_OFF'").size != 6) delay(25)
        }
    } finally { worker.cancelAndJoin() }
    val retention = OutboxRetention(db, writer)
    withTimeout(8000) { while (retention.compactAcknowledged(1) == 0) delay(150) }
    check(runCatching {
        db.transaction(events) { events.publish(key, event.copy(id = 3)) }
    }.exceptionOrNull() is SubmissionExpired)
    db.transaction(events) { events.publish("after-full", event.copy(id = 4)) }
    check(db.fetchAll("SELECT 1 FROM nd_submission WHERE details_compacted").size == 1)
    if (db.fetchAll("SELECT 1 WHERE to_regclass('nd_event_capacity') IS NOT NULL").isNotEmpty()) {
        check(retention.retireAcknowledged() == 1)
        check(retention.retireAcknowledged() == 0)
        check(runCatching {
            db.transaction(events) { events.publish(key, event.copy(id = 3)) }
        }.exceptionOrNull() is SubmissionExpired)
        check(runCatching {
            db.transaction(events) { events.publish(key, event.copy(id = 99)) }
        }.exceptionOrNull() is SubmissionConflict)
    }
    println("PASS active capacity recovered, expired identity preserved")
}

/** Real publication and retention. Only the remote acknowledgements are synthesized for this load. */
private suspend fun exerciseCapacity(db: DbContext, retention: OutboxRetention, event: Delivered) {
    val events = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes, 3, 3))
    val latencies = mutableListOf<Long>()
    val started = kotlin.time.TimeSource.Monotonic.markNow()
    suspend fun submit(id: Int) = db.transaction(events) {
        events.publish("volume-$id", event.copy(id = id.toLong()))
    }
    repeat(10) { batch ->
        repeat(1000) { index ->
            val start = kotlin.time.TimeSource.Monotonic.markNow()
            submit(batch * 1000 + index)
            latencies.add(start.elapsedNow().inWholeMicroseconds)
        }
        check(db.execute("""
            UPDATE nd_outbox SET delivery_state='HANDED_OFF',receipt_id=message_id::text,attempts=1
            WHERE fanout_invocation_id IS NOT NULL AND delivery_state='READY'
        """.trimIndent()).toInt() == 2000)
        var retired = 0
        withTimeout(120000) {
            while (retired < 2000) {
                val compacted = retention.compactAcknowledged(64)
                retired += retention.retireAcknowledged(64)
                if (compacted == 0) delay(100)
            }
        }
        check(retired == 2000)
        check(runCatching { submit(0) }.exceptionOrNull() is SubmissionExpired)
        check(runCatching {
            db.transaction(events) { events.publish("volume-0", event.copy(id = -1)) }
        }.exceptionOrNull() is SubmissionConflict)
        val p99 = latencies.takeLast(1000).sorted()[989]
        println("PASS retired batch ${batch + 1}, elapsed ${started.elapsedNow()}, publish_p99_us=$p99")
    }
    val bytes = db.fetchAll("""
        SELECT (pg_total_relation_size('nd_submission') + pg_total_relation_size('nd_outbox')
            + pg_total_relation_size('nd_submission_slot'))::bigint AS bytes
    """.trimIndent()).single().long("bytes")
    println("PASS 10000 dual-target submissions p99_us=${latencies.sorted()[9899]} bytes=$bytes")
}

private suspend fun verifyRestored(db: DbContext, event: Delivered) {
    val events = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes.reversed()))
    val original = event.copy(id = 3)
    check(DurableClient(db, scope, writer).findSubmission("compact-me") == SubmissionLookup.Expired)
    check(runCatching {
        db.transaction(events) { events.publish("compact-me", original) }
    }.exceptionOrNull() is SubmissionExpired)
    if (getEnv("EVENT_TEST") == "capacity") {
        check(runCatching {
            db.transaction(events) { events.publish("volume-0", event.copy(id = 0)) }
        }.exceptionOrNull() is SubmissionExpired)
    }
    val stale = DurableEvents(db, scope, writer.copy(generation = writer.generation - 1),
        EventRoute(DeliveredEvent, routes))
    check(runCatching {
        db.transaction(stale) { stale.publish("stale", event) }
    }.exceptionOrNull() is OutboxWriterUnavailable)
    val current = DurableEvents(db, scope, writer, EventRoute(DeliveredEvent, routes, 3, 3))
    val group = db.transaction(current) { current.publish("after-cutover", event) }
    check(db.execute("""
        UPDATE nd_outbox SET delivery_state='HANDED_OFF',receipt_id=message_id::text,attempts=1
        WHERE fanout_invocation_id=CAST(:id AS uuid)
    """.trimIndent(), mapOf("id" to group)).toInt() == 2)
    val retention = OutboxRetention(db, writer)
    withTimeout(8000) { while (retention.compactAcknowledged(1) == 0) delay(100) }
    check(retention.retireAcknowledged() == 0)
    check(retention.compactAcknowledged(1) == 1)
    coroutineScope {
        val releases = List(2) { async { retention.retireAcknowledged() } }
        val replays = List(4) { async {
            runCatching { db.transaction(current) { current.publish("after-cutover", event) } }.exceptionOrNull()
        } }
        check(releases.awaitAll().sum() == 2)
        check(replays.awaitAll().all { it is SubmissionExpired })
    }
    println("PASS restored replay, old writer fenced, partial group held, concurrent retirement released two slots once")
}
