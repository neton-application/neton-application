package migration

import kotlinx.coroutines.runBlocking
import neton.application.Neton
import neton.application.generated.GeneratedApplicationModules
import neton.core.annotations.Argument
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

    override suspend fun execute(): Int =
        runner.run(context.args, GeneratedApplicationModules.modules, actions.getValue(action))
}

/** Keep the legacy usage diagnostics ahead of configuration loading and the server precheck. */
internal fun dispatchCommand(args: Array<String>): Int? {
    when (args.firstOrNull()) {
        "list", "help", "--help", "-h", "--version", "-V" -> return runBlocking { Neton.execute(args) }
        "migrate" -> Unit
        else -> return null
    }
    val action = args.getOrNull(1)
    if (action == "--help" || action == "-h") return runBlocking { Neton.execute(args) }
    if (action !in actions) {
        if (action == null) println("usage: application.kexe migrate <status|up|verify>")
        else println("unknown migrate subcommand: '$action' (expected: status | up | verify)")
        return 64
    }

    val runner = MigrationCommandRunner()
    val code = runBlocking {
        Neton.execute(args) { bind(MigrationCommandRunner::class, runner) }
    }
    // Core reports usage as 2 and startup failure as 1. Only a completed status may report pending.
    return when {
        runner.result != null -> code
        code == 2 -> 64
        code == 1 -> 2
        else -> code
    }
}
