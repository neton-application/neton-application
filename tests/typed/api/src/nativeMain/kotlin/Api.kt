package contract

import kotlinx.serialization.Serializable
import neton.core.annotations.Config
import neton.core.annotations.Event
import neton.http.client.ServiceEndpoint

@Config("delivery")
@Serializable
data class DeliveryPolicy(val retentionSeconds: Long)

@Config("window")
@Serializable
data class Window(val acceptSeconds: Long)

@Serializable
data class DeliveryStatus(val status: String, val messageId: String?)

/** The application can use an ordinary Kotlin client without client KSP. */
class Payment(private val http: ServiceEndpoint) {
    suspend fun packet(id: Long): DeliveryStatus = http.get("/red-packet/$id")
    suspend fun transfer(id: Long): DeliveryStatus = http.get("/transfer/$id")
    suspend fun status(event: Delivered): List<DeliveryStatus> = http.post("/status", event)
    suspend fun lookup(kind: String, id: Int): String? =
        http.get("/lookup/${ServiceEndpoint.segment(kind)}", listOf("id" to id.toString()))
    suspend fun missing(): Boolean? = http.get("/missing")
}

@Event("payment.delivered", 1)
@Serializable
data class Delivered(val kind: String, val id: Long, val messageId: String)

@Event("payment.delivery.checked", 1)
@Serializable
data class DeliveryChecked(val id: Long)
