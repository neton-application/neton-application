// 迁移命令在不启动整个应用的情况下直接初始化数据库连接（SqlxDatabase），属于贴着框架的集成代码：
// 框架把这些入口标为内部 API（InternalNetonApi），这里显式声明使用。
@file:OptIn(neton.core.annotations.InternalNetonApi::class)

package migration

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.withContext
import neton.core.module.ModuleInitializer
import neton.database.adapter.sqlx.SqlxDatabase
import neton.database.migration.MigrationCommand
import neton.database.migration.MigrationEngine
import neton.database.migration.MigrationError
import neton.database.migration.MigrationPlan
import neton.database.migration.MigrationResult

internal class MigrationCommandRunner(private val json: Boolean, val hasTimeout: Boolean) {
    var report: MigrationReport? = null
        private set

    private fun finish(value: MigrationReport): Int {
        report = value
        if (!json) TextMigrationReporter.print(value)
        return value.exitCode
    }

    fun invalid(message: String) = finish(MigrationReport.failure(64, "INVALID_ARGUMENTS", message))

    suspend fun run(
        args: Array<String>, modules: List<ModuleInitializer>, command: MigrationCommand,
        dryRun: Boolean, lockTimeout: Int,
    ): Int {
        val result = try {
            runEngine(args, modules, command, dryRun, lockTimeout)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            MigrationReport.failure(2, "MIGRATION_FAILED", "migrate failed: ${e.message}")
        }
        return finish(result)
    }

    private suspend fun runEngine(
        args: Array<String>, modules: List<ModuleInitializer>, command: MigrationCommand,
        dryRun: Boolean, lockTimeout: Int,
    ): MigrationReport {
        val cfg = when (val r = MigrationConfigLoader.load(args)) {
            is MigrationConfigLoader.Result.Ok -> r
            is MigrationConfigLoader.Result.Failure -> return MigrationReport.failure(64, "INVALID_CONFIG", r.message)
        }
        val dbContext = try {
            SqlxDatabase.initialize(cfg.database)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            return MigrationReport.failure(4, "DATABASE_CONNECT_FAILED", "database connect failed: ${e.message}")
        }
        return try {
            val sources = ApplicationMigrationSources.collect(modules, cfg.migration.dialect)
            val engine = MigrationEngine(dbContext, cfg.migration.copy(lockTimeoutSeconds = lockTimeout))
            if (dryRun) {
                val plan = engine.plan(sources)
                MigrationReport(plan.status, plan)
            } else MigrationReport(engine.run(command, sources), table = cfg.migration.historyTable)
        } finally {
            withContext(NonCancellable) { SqlxDatabase.close() }
        }
    }
}

internal class MigrationReport(
    val result: MigrationResult? = null,
    val plan: MigrationPlan? = null,
    val table: String? = plan?.status?.historyTable,
    private val failureCode: Int? = null,
    private val failure: String? = null,
    val text: String? = null,
) {
    companion object {
        fun failure(exit: Int, code: String, message: String? = null) =
            MigrationReport(failureCode = exit, failure = code, text = message)
    }

    private val issue = plan?.blocker?.code ?: when (result) {
        is MigrationResult.Aborted -> result.code
        is MigrationResult.Up -> result.error
        is MigrationResult.Status -> when {
            result.failedCount > 0 -> MigrationError.PREVIOUS_FAILURE
            result.mismatchCount > 0 -> MigrationError.CHECKSUM_MISMATCH
            result.missingCount > 0 -> MigrationError.SCRIPT_MISSING
            else -> null
        }
        is MigrationResult.Verify -> when {
            result.mismatches.isNotEmpty() -> MigrationError.CHECKSUM_MISMATCH
            result.missing.isNotEmpty() -> MigrationError.SCRIPT_MISSING
            else -> null
        }
        null -> null
    }
    val error = failure ?: issue?.name
    val exitCode = failureCode ?: when (issue) {
        MigrationError.CHECKSUM_MISMATCH, MigrationError.SCRIPT_MISSING, MigrationError.HISTORY_MISSING -> 3
        null -> if (result is MigrationResult.Status && result.pendingCount > 0) 1 else 0
        else -> 2
    }
}

private object TextMigrationReporter {
    fun print(report: MigrationReport) {
        val result = report.result ?: return println(report.text)
        for (w in result.warnings) println("WARN: $w")
        report.plan?.let { plan ->
            println("Migration plan (DRY RUN)")
            for (s in plan.pending) println("PENDING [${s.moduleId}] V${s.version}  ${s.description}")
            plan.blocker?.let { println("ABORTED: ${it.reason}") }
            summary(plan.status)
            println("Dry run complete. No changes applied.")
            return
        }
        when (result) {
            is MigrationResult.Aborted -> println("ABORTED: ${result.reason}")
            is MigrationResult.Status -> formatStatus(result)
            is MigrationResult.Up -> formatUp(result)
            is MigrationResult.Verify -> formatVerify(result)
        }
    }

    private fun formatStatus(r: MigrationResult.Status) {
        println("History table: ${r.historyTable}")
        if (!r.historyExists) println("(history table does not exist yet)")
        for (s in r.scripts) {
            val tag = s.state.name.lowercase().padEnd(18)
            val err = s.errorMessage?.let { "  err=${it.take(80)}" } ?: ""
            println("  [$tag] [${s.moduleId}] V${s.version}  ${s.description}$err")
        }
        summary(r)
    }

    private fun summary(r: MigrationResult.Status) {
        println(
            "Summary: ${r.executedCount} executed, ${r.pendingCount} pending, " +
                "${r.mismatchCount} changed, ${r.failedCount} failed"
        )
    }

    private fun formatUp(r: MigrationResult.Up) {
        for (s in r.applied) {
            println("APPLIED [${s.moduleId}] V${s.version}  ${s.description}  (${s.executionMs}ms)")
        }
        r.failedAt?.let { f ->
            println("FAILED  [${f.moduleId}] V${f.version}  ${f.description}  err=${f.errorMessage}")
            println("Aborted. ${r.applied.size} migration(s) applied successfully before failure.")
            return
        }
        if (r.applied.isEmpty()) {
            println("Nothing to migrate. ${r.skipped} script(s) already executed.")
        } else {
            println("Done. ${r.applied.size} migration(s) applied; ${r.skipped} previously executed.")
        }
    }

    private fun formatVerify(r: MigrationResult.Verify) {
        for (m in r.mismatches) {
            println(
                "MISMATCH [${m.moduleId}] V${m.version}  ${m.description}\n" +
                    "  disk:    ${m.diskChecksum}\n" +
                    "  history: ${m.historyChecksum}"
            )
        }
        for (m in r.missing) {
            println("MISSING  [${m.moduleId}] V${m.version}  (in history but no file on disk)")
        }
        println(
            "Verified ${r.verifiedCount} executed script(s): " +
                "${r.mismatches.size} mismatched, ${r.missing.size} missing"
        )
        if (r.ok) println("All checksums match.")
    }
}
