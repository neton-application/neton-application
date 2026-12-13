package migration

import kotlinx.coroutines.runBlocking
import neton.application.Neton
import neton.application.generated.GeneratedApplicationModules
import neton.core.annotations.Argument
import neton.core.annotations.Option
import neton.core.annotations.Command
import neton.core.component.NetonContext
import neton.core.command.NetonCommand
import neton.database.migration.MigrationCommand

private val actions = mapOf(
    "status" to MigrationCommand.STATUS,
    "up" to MigrationCommand.UP,
    "verify" to MigrationCommand.VERIFY,
)

@Command("migrate", "Database migrations: status | up | verify")
internal class MigrateCommand(
    private val context: NetonContext,
    private val runner: MigrationCommandRunner,
) : NetonCommand {
    @Argument("status | up | verify")
    lateinit var action: String

    @Option("--dry-run", "Preview pending scripts without writing (up only)")
    var dryRun = false

    @Option("--format", "text (default) or json")
    var format = "text"

    @Option("--lock-timeout", "Seconds to wait for the upgrade lock (up only, default 60)")
    var lockTimeout = 60

    override suspend fun execute(): Int {
        if (format !in setOf("text", "json") || lockTimeout < 0 ||
            (dryRun && action != "up") || (runner.hasTimeout && (action != "up" || dryRun))) {
            return runner.invalid("Invalid migration options. Run migrate --help.")
        }
        return runner.run(context.args, GeneratedApplicationModules.modules, actions.getValue(action), dryRun, lockTimeout)
    }
}

/** Determine the output channel before Clikt can reject invalid options. */
internal fun dispatchCommand(args: Array<String>): Int? {
    when (args.firstOrNull()) {
        "list", "help", "--help", "-h", "--version", "-V" -> return runBlocking { Neton.execute(args) }
        "migrate" -> Unit
        else -> return null
    }
    val action = args.getOrNull(1)
    if ("--help" in args || "-h" in args) return runBlocking { Neton.execute(args) }
    val json = args.indices.any { i ->
        args[i] == "--format=json" || (args[i] == "--format" && args.getOrNull(i + 1) == "json")
    }
    val runner = MigrationCommandRunner(json, args.any { it.substringBefore('=') == "--lock-timeout" })
    val code = when {
        action == null -> runner.invalid("usage: application.kexe migrate <status|up|verify>")
        action !in actions -> runner.invalid("unknown migrate subcommand: '$action' (expected: status | up | verify)")
        args.count { it.substringBefore('=') == "--format" } > 1 -> runner.invalid("Duplicate --format")
        else -> runBlocking {
            Neton.executeWithDiagnostics(args, { if (!json) println(it) }) {
                bind(MigrationCommandRunner::class, runner)
                if (json) bind(neton.logging.LoggerFactory::class, MigrationDiagnostics)
            }
        }
    }
    // Core usage and startup failures precede the runner. Never misreport these as pending.
    val exit = when {
        runner.report != null && runner.report?.exitCode == code -> code
        runner.report == null && code == 2 -> 64
        else -> 2
    }
    if (json) {
        val report = runner.report?.takeIf { it.exitCode == exit }
            ?: MigrationReport.failure(exit, if (exit == 64) "INVALID_ARGUMENTS" else "COMMAND_FAILED")
        println(report.json(action?.takeIf { it in actions }, "--dry-run" in args))
    }
    return exit
}
