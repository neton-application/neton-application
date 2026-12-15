package contract

import neton.core.annotations.EventHandler
import neton.core.annotations.Logic
import neton.core.config.ConfigRef
import neton.database.api.DbContext

@Logic
class PaymentQueries(val payment: Payment,
    val policy: ConfigRef<DeliveryPolicy>, val window: ConfigRef<Window>)

@Logic
class HistoryStore {
    suspend fun insert(db: DbContext, event: Delivered) {
        db.execute("INSERT INTO history VALUES (:kind, :id, :message)",
            mapOf("kind" to event.kind, "id" to event.id, "message" to event.messageId))
    }
}

@EventHandler("history.record")
class DeliveryHistory(private val store: HistoryStore) {
    suspend fun record(db: DbContext, event: Delivered) = store.insert(db, event)

    suspend fun checked(db: DbContext, event: DeliveryChecked) {
        db.execute("INSERT INTO delivery_checks VALUES (:id)", mapOf("id" to event.id))
    }
}

@EventHandler("history.count")
class DeliveryCounts {
    suspend fun count(db: DbContext, event: Delivered) {
        db.execute("INSERT INTO counts VALUES (:kind)", mapOf("kind" to event.kind))
    }
}
