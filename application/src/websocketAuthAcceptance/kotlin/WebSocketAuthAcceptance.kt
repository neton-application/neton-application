@file:OptIn(kotlin.concurrent.atomics.ExperimentalAtomicApi::class, neton.websocket.spi.ExperimentalWebSocketEngineApi::class)

package fixture

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import neton.core.http.HandlerArgs
import neton.core.http.HttpContext
import neton.core.http.HttpMethod
import neton.core.interfaces.RouteDefinition
import neton.core.interfaces.RouteHandler
import neton.core.interfaces.SecurityAttributes
import neton.routing.post
import neton.websocket.WebSocketAuthorization
import neton.websocket.WebSocketLogin
import neton.websocket.WebSocketLoginStatus
import neton.websocket.WebSocketMessage
import neton.websocket.webSocketEndpoint
import neton.websocket.websocket
import runApplication
import security.RealmIdentity
import kotlin.concurrent.atomics.AtomicReference

private class Probe(val realm: String, val sessionId: String, val phase: String) {
    val captured = CompletableDeferred<Unit>()
    val release = CompletableDeferred<Unit>()
    val rejected = CompletableDeferred<Boolean>()
}

fun main(args: Array<String>) {
    val probe = AtomicReference<Probe?>(null)
    runApplication(
        args,
        extraComponents = { websocket { pingIntervalMillis = 0 } },
        extraRoutes = {
            for (group in listOf("admin", "app")) {
                registerRoute(RouteDefinition(
                    pattern = "/__acceptance/ws-auth",
                    method = HttpMethod.GET,
                    requireAuth = true,
                    routeGroup = group,
                    handler = object : RouteHandler {
                        override suspend fun invoke(context: HttpContext, args: HandlerArgs): Any? = error("Upgrade required")
                    },
                    upgrade = webSocketEndpoint(continuousAuthentication = true) { session ->
                        session.incoming.collect { message ->
                            if (message is WebSocketMessage.Text) {
                                val id = checkNotNull(session.handshake.identity).id
                                val claim = message.value.removePrefix("activity:")
                                if (message.value == "echo") session.send("$id:echo")
                                else if (!message.value.startsWith("activity:") || claim.toLongOrNull() == null) session.send("invalid")
                                else if (claim != id) session.send("forbidden")
                                else {
                                    session.reportAuthorizedActivity()
                                    session.send("accepted")
                                }
                            }
                        }
                    },
                ))
                for (phase in listOf("check", "before-touch", "after-touch")) registerRoute(RouteDefinition(
                    pattern = "/__acceptance/ws-auth/arm/$phase",
                    method = HttpMethod.POST,
                    requireAuth = true,
                    routeGroup = group,
                    handler = object : RouteHandler {
                        override suspend fun invoke(context: HttpContext, args: HandlerArgs): Any? {
                            val identity = context.getAttribute(SecurityAttributes.IDENTITY) as RealmIdentity
                            check(probe.compareAndSet(null, Probe(identity.realm, checkNotNull(identity.sessionId), phase)))
                            return null
                        }
                    },
                ))
            }
            post("/__acceptance/ws-auth/await") {
                withTimeout(3000) { checkNotNull(probe.load()).captured.await() }
                null
            }
            post("/__acceptance/ws-auth/release") {
                val armed = checkNotNull(probe.exchange(null))
                armed.release.complete(Unit)
                if (armed.phase == "before-touch") check(withTimeout(3000) { armed.rejected.await() })
                null
            }
        },
        extraStart = { ctx ->
            val authority = ctx.get(WebSocketAuthorization::class)
            ctx.bind(WebSocketAuthorization::class, WebSocketAuthorization { identity ->
                val binding = authority.bind(identity) ?: return@WebSocketAuthorization null
                val actor = identity as RealmIdentity
                object : WebSocketLogin by binding {
                    private fun matching(): Probe? = probe.load()?.takeIf { it.realm == actor.realm && it.sessionId == actor.sessionId }

                    private suspend fun pause(armed: Probe) {
                        check(armed.captured.complete(Unit))
                        withContext(NonCancellable) { withTimeout(3000) { armed.release.await() } }
                    }

                    override suspend fun check(initial: Boolean): WebSocketLoginStatus? {
                        val result = binding.check(initial)
                        if (initial && result != null) matching()?.takeIf { it.phase == "check" }?.let { pause(it) }
                        return result
                    }

                    override suspend fun touch(): WebSocketLoginStatus? {
                        val armed = matching()
                        if (armed?.phase == "before-touch") return withContext(NonCancellable) {
                            pause(armed)
                            val result = binding.touch()
                            armed.rejected.complete(result == null)
                            result
                        }
                        val result = binding.touch()
                        if (armed?.phase == "after-touch") {
                            checkNotNull(result)
                            pause(armed)
                        }
                        return result
                    }
                }
            })
        },
    )
}
