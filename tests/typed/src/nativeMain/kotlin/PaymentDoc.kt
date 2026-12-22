@file:OptIn(neton.core.annotations.InternalNetonApi::class)

package contract

import kotlinx.cinterop.ExperimentalForeignApi
import kotlinx.cinterop.addressOf
import kotlinx.cinterop.convert
import kotlinx.cinterop.usePinned
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import logic.moneyDeliveryOf
import neton.core.Neton
import neton.core.annotations.*
import neton.core.config.getEnv
import neton.database.adapter.sqlx.SqlxDatabase
import neton.database.api.DbContext
import neton.database.config.DatabaseConfig
import neton.database.config.DatabaseDriver
import neton.doc.annotations.*
import neton.doc.doc
import neton.doc.exportDoc
import neton.http.http
import neton.routing.routing

@Serializable
@ApiModel("支付消息投递结果")
data class PaymentDelivery(
    @ApiField("投递状态") val state: String,
    @SerialName("message_id") @ApiField("消息编号") val messageId: String?,
)

@Serializable
data class ReceiptContext(
    val state: String,
    val channel: String,
    val locale: String?,
    val view: String,
    val note: String?,
    @kotlinx.serialization.Transient val internalOnly: String = "MUST_NOT_LEAK",
)

@ApiTag("Payment", "支付")
@Controller("/payment")
class PaymentController(private val paymentDb: DbContext) {
    /** PRIVATE_KDOC */
    @Get("/{kind}")
    @ApiOperation("查询投递结果", id = "paymentDelivery")
    @ApiResponse(200, "当前投递结果", PaymentDelivery::class)
    @ApiResponse(400, "业务编号缺失或格式错误")
    suspend fun delivery(
        @PathVariable kind: String,
        @Query("ref_id") @ApiField("业务编号", example = "1") id: Long,
        @Query details: Boolean = true,
    ): PaymentDelivery {
        val (state, message) = moneyDeliveryOf(paymentDb, kind, id)
        return PaymentDelivery(state, message.takeIf { details })
    }

    /** 批量查询投递状态
     *
     * @param ids 业务编号列表
     */
    @Get("/{kind}/batch")
    @ApiOperation(id = "batchDelivery")
    suspend fun batch(@PathVariable kind: String, @Query ids: List<Long>): List<PaymentDelivery> =
        ids.map { delivery(kind, it) }

    @Deprecated("Fixture for existing receipt consumers")
    @Get("/{kind}/receipt/{id}")
    @ApiOperation(id = "receiptContext", tags = ["Payment", "Receipt", "Receipt"])
    @ApiResponse(400, "缺少视图或编号无效")
    suspend fun receipt(
        @PathVariable kind: String,
        @PathVariable id: Long,
        @Header("X-Channel") channel: String,
        @Header("X-Locale") locale: String?,
        @Cookie("view") view: String,
        @Query note: String?,
    ) = ReceiptContext(delivery(kind, id).state, channel, locale, view, note)

    @ApiHidden("diagnostic")
    @Get("/internal/status")
    fun status() = "running"
}

@OptIn(ExperimentalForeignApi::class)
fun exportPayment(toFile: Boolean) {
    val result = exportDoc(listOf(neton.core.generated.GeneratedInitializer)) {
        title = "typed"
        version = "1.0"
    }
    val output = "${result.document}\n${result.coverage}\n"
    if (!toFile) return print(output)
    // Native Windows console encoding must not change the exported UTF-8 contract.
    val bytes = output.encodeToByteArray()
    val file = checkNotNull(platform.posix.fopen("export", "wb"))
    try {
        bytes.usePinned {
            check(platform.posix.fwrite(it.addressOf(0), 1u.convert(), bytes.size.convert(), file).toInt() == bytes.size)
        }
    } finally {
        check(platform.posix.fclose(file) == 0)
    }
}

fun servePayment(args: Array<String>) {
    val paymentDb = SqlxDatabase.initialize(DatabaseConfig(DatabaseDriver.POSTGRESQL, getEnv("DB")!!))
    Neton.run(args) {
        bind(DbContext::class, paymentDb)
        modules(neton.core.generated.GeneratedInitializer)
        http { port = getEnv("PORT")!!.toInt() }
        routing {}
        if (getEnv("DOC_CUSTOM") == "yes") doc {
            openApi { path = "/api/spec.json" }
            scalar { path = "/api/docs" }
        } else doc()
    }
}
