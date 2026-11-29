import kotlin.system.exitProcess
import migration.MigrationCommandRunner
import migration.MigrationStartupPrecheck
import neton.core.Neton
import neton.core.component.cors
import neton.core.generated.GeneratedNetonConfigRegistry
import neton.database.database
import neton.jobs.jobs
import neton.http.http
import neton.http.client.HttpClient
import neton.http.client.HttpClientProvider
import neton.http.client.create
import neton.core.component.NetonContext
import neton.core.component.NetonLifecycle
import neton.core.interfaces.RequestEngine
import neton.redis.redis
import neton.routing.routing
import neton.security.security
import neton.storage.storage

// MANIFEST-P2: 模块列表唯一来源是 application/build.gradle.kts 的
// `ksp { arg("neton.modules", "...") }`。KSP 生成 GeneratedApplicationModules,
// migrate / precheck / serve 三处共用 —— 不再手写 import + 三份列表。
import neton.application.generated.GeneratedApplicationModules

fun main(args: Array<String>) = runApplication(args)

internal fun runApplication(
    args: Array<String>,
    extraComponents: Neton.LaunchBuilder.() -> Unit = {},
    extraRoutes: RequestEngine.() -> Unit = {},
    extraStart: suspend (NetonContext) -> Unit = {},
) {
    // ====== Migrate 子命令路径 ======
    // `./application.kexe migrate <status|up|verify>` — 只跑 migration engine,
    // 不启动 HTTP / scheduler / WebSocket / controllers / seed。SPEC §五。
    if (args.firstOrNull() == "migrate") {
        val code = MigrationCommandRunner.run(args, GeneratedApplicationModules.modules)
        exitProcess(code)
    }

    // ====== Startup migration precheck (SPEC §0.6 红线) ======
    // 正常启动绝不自动 migrate。检查 pending/failed/mismatch,有就 fail-fast。
    // 与上方 migrate 子命令共用同一份模块列表 + ApplicationMigrationSources.collect。
    MigrationStartupPrecheck.check(args, GeneratedApplicationModules.modules)?.let { reason ->
        println("================== STARTUP ABORTED ==================")
        println(reason.trimEnd())
        println("=====================================================")
        exitProcess(1)
    }

    Neton.run(args) {
        configRegistry(GeneratedNetonConfigRegistry)

        // 出站 HTTP 客户端：应用创建、应用绑定、应用关闭。地址写在部署配置里的调用（storage、ai、人机验证）
        // 借用这一个实例，各自按请求给超时。地址来自用户 / 内容 / 后台运行期数据的（短信与邮件渠道、支付平台网关、
        // 媒体转存）走受控客户端：module-system 按 application.conf [egress] 绑定 GuardedHttpClientProvider，
        // 经下面的 provider 建。引擎是 neton-http 内置的（基于 netonstream io），源码里不出现引擎名。
        val outboundHttp = HttpClient.create {
            connectMillis = 3_000
            requestMillis = 15_000
            socketMillis = 15_000
        }
        bind(HttpClient::class, outboundHttp)
        // 需要按运行时配置建客户端的地方（受控客户端、AI 网关的渠道客户端）通过这个 provider 建，模块自己不带引擎。
        bind(HttpClientProvider::class, HttpClientProvider { HttpClient.create(it) })
        onStart {
            val context = get(NetonContext::class)
            context.lifecycle.register("outbound-http-client", object : NetonLifecycle {
                override suspend fun start() = Unit
                override suspend fun stop() = outboundHttp.close()
            })
            extraStart(context)
        }

        // CORS via DSL —— neton 的 TomlParser 不支持 array 语法，application.conf
        // 里写 [cors] allowedOrigins = [...] 会被吞掉（详见 HttpComponent.kt:36），
        // 走 DSL 绕开 TOML。
        //
        // **dev 默认放开所有 origin**（admin 5666 / privchat-app 7456-7460 /
        // privchat-web 5173 / cocos 7458 等多前端端口频繁变动，逐一维护 allowlist
        // 持续踩 CORS）。allowCredentials=false 时 `*` 合法。
        //
        // **生产部署必须收紧**到正式域名白名单 —— 改这里之前先确认 prod 配置不是
        // 这条路径（理论上 prod 走另一份配置 / 反向代理拦下）。
        http {
            cors {
                allowedOrigins = listOf("*")
                allowedMethods = listOf("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS")
                allowedHeaders = listOf("*")
                allowCredentials = false
                maxAgeSeconds = 3600
            }
        }

        // database 启动只做连接初始化与探活。
        // 严禁在此或任何 ModuleInitializer 中调用 ensureTable()/ALTER 等 schema 变更逻辑。
        // schema 演进的唯一权威路径是 `application.kexe migrate up`（各模块 sql/postgresql/V*.sql 编译进二进制）。
        // 详见架构边界：neton-docs/docs/spec/migration.md
        database { }

        // Authentication and permission evaluation are wired by module-system (config.SystemSecurityConfig).
        security { }

        // Redis 装载（SMS code 暂存、限流、token 黑名单等都需要）。
        // 配置文件 config/redis.conf；缺省 host=127.0.0.1 port=6379。
        redis { }

        // 定时任务调度（RP-7-B1）。@Job 代码定义 handler；module-infra 的 DbBackedJobConfigSource
        // 让 infra_jobs 成为运行期真源（启用/停用），JobLogListener 写 infra_job_logs 执行日志。
        // 需在 redis 之后（SINGLE_NODE 依赖 LockManager）、modules 之前（@Job 片段在模块 init 注册）。
        jobs { }

        // 文件存储：用户态上传统一走 default source（spec
        // MODULE_MEMBER_PROFILE_SPEC §4.2）。配置在 config/storage.conf；
        // 第一版 local，后续切 S3 / OSS 不需要业务代码改动。
        storage { }

        // routing { } 已内置限流能力（Redis 优先，无 Redis 降级本地内存）
        // @RateLimit 注解标注的接口将自动生效
        routing(extraRoutes)
        extraComponents()

        // 业务模块 + 应用自身的 @Controller（如 HomeController）；后者由 KSP 生成的
        // GeneratedInitializer 注册，必须显式传入，框架不再隐式调用它。
        modules(*GeneratedApplicationModules.modules.toTypedArray(), neton.core.generated.GeneratedInitializer)
    }
}
