package contract

import neton.http.client.IpAddress

internal fun withReleases(block: (Releases) -> Unit) = block(object : Releases() {
    @kotlin.concurrent.Volatile private var release = "first"
    @kotlin.concurrent.Volatile private var discoverable = false
    override suspend fun currentRelease() = release
    override suspend fun readRelease(release: String) = releaseFiles(release)
    override suspend fun publish(expected: String, next: String) {
        check(release == expected)
        release = next
    }
    override suspend fun addresses() =
        if (discoverable) listOf(IpAddress.parse("127.0.0.1")!!) else emptyList()
    override suspend fun register() { discoverable = true }
    override suspend fun unregister() { discoverable = false }
})
