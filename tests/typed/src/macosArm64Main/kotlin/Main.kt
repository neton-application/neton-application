@file:OptIn(neton.core.annotations.InternalNetonApi::class)

package contract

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

private class Releases : ExternalConfigSource {
    @kotlin.concurrent.Volatile var release = "first"
    val rejected = CompletableDeferred<Unit>()
    override suspend fun currentRelease() = release
    override suspend fun readRelease(release: String) = mapOf(
        "window.conf" to "acceptSeconds = " + if (release == "second") 60 else 120,
        "delivery.conf" to "retentionSeconds = " + when (release) {
            "first" -> 600
            "bad" -> 30
            else -> 900
        })
}

private val scope = OutboxScope("payments", "local", "payment")
private val writer = OutboxWriter("outbox-fixture", 1)
private val routes = listOf(OutboxFanOutTarget("history.record", "history"), OutboxFanOutTarget("history.count", "history"))

fun main(args: Array<String>) {
    val port = getEnv("PORT")!!.toInt()
    val releases = Releases()
    lateinit var logic: PaymentQueries
    lateinit var configs: ConfigRegistry
    val handlers = EventHandlers(scope, "history")
    val db = SqlxDatabase.initialize(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("DB")!!))
    suspend fun status(kind: String, id: Long): String {
        val (state, message) = moneyDeliveryOf(db, kind, id)
        return Json.encodeToString(DeliveryStatus.serializer(), DeliveryStatus(state, message))
    }
    Neton.run(args) {
        bind(EventHandlers::class, handlers)
        configs(DeliveryPolicySpec, WindowSpec) {
            val valid = it.get<DeliveryPolicy>().retentionSeconds >= it.get<Window>().acceptSeconds
            if (!valid) releases.rejected.complete(Unit)
            require(valid)
        }
        externalConfig(releases, setOf("delivery.conf", "window.conf"), 100, 100) {}
        serviceClients {
            val endpoint = service("payment", "http://payment.test:$port", staticServiceAddresses(IpAddress.parse("127.0.0.1")!!),
                OutboundAddressPolicy(setOf(port), setOf("payment.test"), listOf(IpNetwork.parse("127.0.0.1/32"))),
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
                releases.release = "bad"
                withTimeout(5000) { releases.rejected.await() }
                check(logic.policy.snapshot().release == "first")
                releases.release = "second"
                withTimeout(5000) { while (logic.policy.snapshot().release != "second") delay(20) }
                check(logic.policy.current().retentionSeconds == 900L && logic.window.current().acceptSeconds == 60L)
                check(pinned.get<DeliveryPolicy>().retentionSeconds == 600L && pinned.get<Window>().acceptSeconds == 120L)
                val api = logic.payment
                check(api.packet(1) == DeliveryStatus("PROCESSING", null))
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
            UPDATE pay_money_message_notification_outbox SET status=1, server_message_id=:message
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
    println("PASS active capacity recovered, expired identity preserved")
}
