@file:OptIn(neton.core.annotations.InternalNetonApi::class)

package contract

import logic.moneyDeliveryOf
import neton.application.Neton
import neton.core.annotations.Controller
import neton.core.annotations.Get
import neton.core.config.getEnv
import neton.database.adapter.sqlx.SqlxDatabase
import neton.database.api.DbContext
import neton.database.config.DatabaseConfig
import neton.database.config.DatabaseDriver
import neton.http.http
import neton.routing.get
import neton.routing.routing

@Controller("/cost")
class CostController(private val db: DbContext) {
    @Get("/{id}")
    suspend fun delivery(id: Long): DeliveryStatus {
        val (state, message) = moneyDeliveryOf(db, "RED_PACKET", id)
        return DeliveryStatus(state, message)
    }
}

fun main(args: Array<String>) = Neton.run(args) {
    val db = SqlxDatabase.initialize(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("DB")!!))
    bind(DbContext::class, db)
    installVariant()
    http { port = getEnv("PORT")!!.toInt() }
    routing { get("/ready") { it.response.text("ready") } }
}
