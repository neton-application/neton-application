package contract

import neton.core.annotations.EventHandler
import neton.database.api.DbContext
import neton.durable.EventHandlers
import neton.durable.OutboxScope

@EventHandler("history.record")
class CostHistory {
    suspend fun record(db: DbContext, event: Delivered) {
        db.execute("INSERT INTO history VALUES (:kind, :id, :message)",
            mapOf("kind" to event.kind, "id" to event.id, "message" to event.messageId))
    }
}

fun neton.core.Neton.LaunchBuilder.installVariant() {
    bind(EventHandlers::class, EventHandlers(OutboxScope("payments", "local", "payment"), "history"))
    configs(DeliveryPolicySpec, WindowSpec) {
        require(it.get<DeliveryPolicy>().retentionSeconds >= it.get<Window>().acceptSeconds)
    }
}
