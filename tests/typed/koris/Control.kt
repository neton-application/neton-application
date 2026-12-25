package contract

import koris.withKoris
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.flow.onEach
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.collect
import neton.core.config.getEnv
import neton.http.client.IpAddress

internal fun withReleases(block: (Releases) -> Unit) = runBlocking {
    withKoris("payment", requireNotNull(getEnv("PAYMENT_KORIS_PORT")).toInt()) { client ->
        val config = client.config("payment")
        check(client.publish("payment", null, "first", releaseFiles("first")))
        block(object : Releases() {
            private var lease: Long? = null
            override suspend fun currentRelease() = config.currentRelease()
            override suspend fun readRelease(release: String) = config.readRelease(release)
            override suspend fun publish(expected: String, next: String) {
                withTimeout(5000) {
                    var initial = true
                    client.changes("payment").onEach {
                        if (initial) {
                            initial = false
                            check(client.publish("payment", expected, next, releaseFiles(next)))
                        } else {
                            check(config.currentRelease() == next)
                        }
                    }.take(2).collect()
                }
                check(!client.publish("payment", expected, "stale", releaseFiles(expected)))
            }
            override suspend fun addresses() = client.addresses("payment").map {
                requireNotNull(IpAddress.parse(it))
            }
            override suspend fun register() {
                lease = client.registerPortableSession("payment", "local", "127.0.0.1").leaseId
            }
            override suspend fun unregister() {
                client.revoke(requireNotNull(lease))
                check(addresses().isEmpty())
                print("KORIS_PAYMENT_OK\n")
            }
        })
    }
}
