package migration

import kotlinx.serialization.json.*
import neton.database.migration.MigrationResult
import neton.logging.Fields
import neton.logging.LogLevel
import neton.logging.Logger
import neton.logging.LoggerFactory

/** The machine protocol owns stdout. Never forward driver messages, SQL or configuration values. */
internal object MigrationDiagnostics : LoggerFactory, Logger {
    override fun get(name: String) = this
    override fun isEnabled(level: LogLevel) = false
    override fun trace(msg: String, fields: Fields) = Unit
    override fun debug(msg: String, fields: Fields) = Unit
    override fun info(msg: String, fields: Fields) = Unit
    override fun warn(msg: String, fields: Fields, cause: Throwable?) = Unit
    override fun error(msg: String, fields: Fields, cause: Throwable?) = Unit
}

internal fun MigrationReport.json(action: String?, dryRun: Boolean): String = buildJsonObject {
    val status = result as? MigrationResult.Status ?: (result as? MigrationResult.Aborted)?.status
    val up = result as? MigrationResult.Up
    val verify = result as? MigrationResult.Verify
    put("schemaVersion", 1)
    put("command", "migrate")
    put("action", action)
    put("dryRun", dryRun)
    put("exitCode", exitCode)
    put("outcome", when (exitCode) {
        0 -> "OK"
        1 -> "PENDING"
        else -> "FAILED"
    })
    put("historyTable", table)
    put("historyExists", when {
        status != null -> status.historyExists
        up != null || verify != null -> true
        error == "HISTORY_MISSING" -> false
        else -> null
    })
    putJsonObject("summary") {
        put("executed", status?.executedCount ?: up?.skipped ?: verify?.verifiedCount ?: 0)
        put("pending", status?.pendingCount ?: 0)
        put("applied", up?.applied?.size ?: 0)
        put("changed", status?.mismatchCount ?: verify?.mismatches?.size ?: 0)
        put("missing", status?.missingCount ?: verify?.missing?.size ?: 0)
        put("failed", status?.failedCount ?: if (up?.failedAt != null) 1 else 0)
    }
    putJsonArray("scripts") {
        val views = plan?.pending ?: status?.scripts ?: verify?.let { it.mismatches + it.missing }.orEmpty()
        views.forEachIndexed { index, script ->
            addJsonObject {
                if (plan != null) put("order", index + 1)
                put("moduleId", script.moduleId)
                put("version", script.version)
                put("description", script.description)
                put("state", script.state.name)
                put("checksum", script.diskChecksum)
                put("historyChecksum", script.historyChecksum)
            }
        }
        if (up != null) (up.applied + listOfNotNull(up.failedAt)).forEachIndexed { index, script ->
            addJsonObject {
                put("order", index + 1)
                put("moduleId", script.moduleId)
                put("version", script.version)
                put("description", script.description)
                put("state", if (script.success) "APPLIED" else "FAILED")
                put("executionMs", script.executionMs)
            }
        }
    }
    putJsonArray("warnings") { result?.warnings?.forEach { add(it) } }
    if (error == null) put("error", JsonNull) else putJsonObject("error") {
        put("code", error)
        put("message", when (error) {
            "MIGRATION_LOCK_TIMEOUT" -> "Timed out waiting for the migration lock."
            "MIGRATION_LOCK_LOST" -> "Migration session unavailable. Verify history before retrying."
            "PREVIOUS_FAILURE" -> "Resolve failed migrations before upgrading."
            "SCRIPT_MISSING" -> "A previously applied script is missing."
            "SCRIPT_FAILED" -> "A migration script failed."
            "CHECKSUM_MISMATCH" -> "Applied script checksum differs from history."
            "HISTORY_MISSING" -> "Migration history table does not exist."
            "DATABASE_CONNECT_FAILED" -> "Database connection failed."
            "INVALID_CONFIG" -> "Invalid migration configuration."
            "INVALID_ARGUMENTS" -> "Invalid arguments. Run migrate --help."
            else -> "Migration command failed."
        })
        put("retryable", error == "MIGRATION_LOCK_TIMEOUT")
    }
}.toString()
