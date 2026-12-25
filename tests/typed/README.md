# 支付交付契约验收

在 macOS ARM64 上使用 JDK 17、Xcode、Python 3 和 PostgreSQL 17 命令行工具。先把 PostgreSQL 的 bin 目录加入 PATH。在应用仓库根目录运行，参数指向包含类型化配置、HTTP 和事件支持的 Neton 源码。

```bash
tests/typed/check.sh ~/projects/Neton/neton
```

脚本使用应用的 Gradle wrapper 和 Maven Central 发布的 Neton 及 KSP，框架检出仅提供测试工具和 SQL，按需装配本目录为 downstream-contract。Gradle 只复制同级 neton-application-module-finance 中的 MoneyMessageDelivery.kt、RedPacketOrder.kt 和 MoneyTransferOrder.kt 参与编译。没有替换发行版 dependencies.lock，没有装配生产支付服务。临时 PostgreSQL 实例仅监听回环地址，结束时销毁。

- 发送端加载支付 V001 及 Durable Outbox，接收端加载 COMMITTED Inbox。测试写入两条待处理通知，复用 moneyDeliveryOf 判断红包和转账状态。
- 测试服务使用可切换空结果和回环地址的 ServiceAddressSource和内存版 ExternalConfigSource。通过实际 HTTP 访问查询路由。验证错误配置不替换旧版本、正确版本恢复及操作快照保持一致。
- 模拟 IM 已回执，事务内更新支付通知并提交交付历史事件。强制回滚一次再提交，验证两者同步。Dispatcher 在进程内传送事件到独立数据库，检查错版、摘要不匹配、消费者写完后抛错、重投及回执复用。
- 验收不实际划款、投递 IM 卡片或连接 Consul。history 仅为测试投影，不能替代支付账本或原通知 worker。

## AR 验收

api 子模块提供事件、配置和查询类型。Payment 使用普通 Kotlin 方法统一调用 payment 端点，覆盖 GET、Query、JSON POST、列表和可空 404。应用在 serviceClients 中绑定实例。生产模块同进程查询继续直接调用 Logic，无需发回环 HTTP。

主模块由生成的应用入口初始化业务依赖和两个独立的类级事件订阅。保持 history.record 与 history.count 原有身份，HistoryStore 通过构造函数注入。history.record 根据方法参数分别处理 Delivered 和 DeliveryChecked，history.count 只接受 Delivered。测试验证两个支付回执的四次独立交付、一条核对事件、错误类型拒绝、四次并发重试、载荷冲突、写入回滚和回执复用。

五条未压缩记录之后再单独投递一条历史记录。第六个活跃载荷占满配额，下一次入队须回滚。安全压缩后旧键仍拒绝重用，新键可入队。最终一条入队记录未投递，随临时数据库销毁。默认模式永久身份上限仍为 4096。

## 如何定位失败

本轮使用 [Neton 1.2.0-beta.1](https://github.com/netonframework/neton/tree/v1.2.0-beta.1)。将财务模块检出到应用仓库的同级目录。先确认当前用户可以运行 initdb 和 pg_ctl。验收成功时进程退出码为 0，日志包含下行。

```text
PASS delivery policy, discovered payment queries, transactional publish, rollback and replay
```

| 观察点 | 能判断什么 | 优先核对 |
| --- | --- | --- |
| [API](api/src/nativeMain/kotlin/Api.kt) 与 [业务类](src/nativeMain/kotlin/Contracts.kt) 编译 | 对外协议可跨模块使用，业务方法名可以重构 | KSP 生成的 Spec 和 Event，类级订阅 ID 与方法参数 |
| [启动与查询](src/nativeMain/kotlin/Main.kt) | 真实 HTTP 读取支付状态，配置发布不会改变已开始操作的策略 | 逻辑服务名、两份配置的同版校验、可空返回类型 |
| 支付通知回滚 | 可以安全重试同一次提交 | 业务 SQL 与 publish 是否共用事务，业务键与载荷是否保持一致 |
| history、counts、delivery_checks | 同一事件可产生两个独立结果，核对事件只写入核对表 | 先核对目标，再核对事件名和版本，消费写入须使用传入的 DbContext |
| 新提交失败但可重投旧操作 | 活跃额度与历史身份是两种资源 | 区分未压缩条数与累计目标数，禁止清表或换键重试 |

上线前还需独立验证生产配置源、服务发现、跨进程认证、IM 回执幂等与长期容量。此处的进程内投递不覆盖这些边界。

## AR-10 可选容量验收

从应用仓库根目录运行，PostgreSQL 工具还需包含 pg_dump 和 pg_restore。默认不设置 EVENT_TEST 时继续覆盖旧模式。

```bash
EVENT_TEST=reusable tests/typed/check.sh ~/projects/Neton/neton
EVENT_TEST=capacity tests/typed/check.sh ~/projects/Neton/neton
```

reusable 启用 V079 和 V084。原来的支付验收完成后，检查过期键与异载荷冲突，停写封存、完整迁库并在新代际重试。还会从同一份备份建立只能核对、不能写入的隔离副本。负向测试预期会输出 PostgreSQL 拒绝信息，以退出码和 PASS 断言为准。

capacity 在此基础上用独立 Native 进程分十批发布一万笔双目标事件。真实执行发布、压缩、整组释放与恢复，批量部分以 SQL 生成回执，避免把模拟数据写入支付历史投影。每批重试最早的键，最终迁移包含 20007 个身份的库。P99 只计单次发布事务，空间为三张表与索引的总大小。不要将测试吞吐当作生产支付或 IM 投递能力。

## DOC-05 支付契约验收

设置 `DOC_TEST=1` 再运行 `bash tests/typed/check.sh /path/to/neton`。除原有 PostgreSQL 测试外，还需 npm 和 Node。可设置 `NETON_SCALAR_ARCHIVE` 指向预下载的 Scalar 1.88.0 npm 压缩包。Redocly 2.84.0 和 TypeScript 5.9.3 使用 npm 缓存或按需获取。

`export` 模式从生成的 Controller 注册表输出两行 JSON，不启动数据库和 HTTP。验收使用 `export --file` 在临时工作目录写入 UTF-8 文件 `export`，避免 Windows 控制台转换中文。`docs` 模式使用同一注册表、构造器注入的 DbContext 和财务模块真实的 moneyDeliveryOf。只在临时数据库写入测试数据。测试核对单笔、批量、重复 Query、缺参和格式错误，检查隐藏接口仍能运行，并逐字节比较静态和在线 JSON。生产、未知和缺省环境不会注册文档入口。此 Controller 只在验收工程中使用，未发布为生产支付 API。

可用 `-PdocKDoc=true` 单独编译并运行 `downstream-contract.kexe export` 核对批量接口的 KDoc 回退。正常验收使用默认关闭的配置。

运行 `python3 tests/typed/doc_metadata.py /path/to/neton --include-build /path/to/neton -Pnetonstream.local=false` 可在临时副本验证 KDoc 开关、第三方同名注解、Controller 增删、Gradle 缓存恢复、构造参数与属性说明冲突，以及错误响应类型。不会改写业务源码。

### 跨平台与诊断

同一份 nativeMain 源码按主机选择 macosArm64、linuxX64 或 mingwX64。Linux 和 Windows 的候选命令见 [.github/workflows/typed-contract.yml](../../.github/workflows/typed-contract.yml)，Windows 使用 Git Bash。只检出公开依赖，沿用现有公开 WebSocket 验收构建配置，实际运行 downstream-contract。检查 PostgreSQL 工具在 PATH 中，使用 Python 3.10+。每轮单独初始化回环数据库。

```bash
DOC_TEST=1 EVENT_TEST=reusable bash tests/typed/check.sh ../neton
python3 tests/typed/doc_metadata.py ../neton --include-build ../neton -Pnetonstream.local=false
```

运行期使用正式发布的 beta.1。编译期诊断使用 dependencies.lock 锁定的框架源码，重复 Header 和空 Cookie 名在 beta.1 尚未被拒绝。

先拒绝错误配置，再切到 second，发现结果从空恢复到可用。PAYMENT_DIAG 只输出测试状态、版本、逻辑目标和关联 ID。按 fanout_invocation_id 查整组，再按 target_id 对比 READY 与 HANDED_OFF 的 operation_id。脚本逐行校验七条诊断，额外字段也会失败。进程退出沿用 reference_gate，检查退出码、端口和数据库连接。终止清理仅用于异常退出，不能形成通过证据。

## AR-13 支付查询 Release 对照

需要含本轮路由及 Cookie 诊断的框架工作区。在应用根目录运行，下例通过 Gradle 组合构建选择本地框架。

```bash
N="$HOME/projects/Neton/neton"
PAYMENT_COST=1 bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false
DOC_TEST=1 EVENT_TEST=reusable bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false
python3 -B tests/typed/doc_metadata.py "$N" --include-build "$N" -Pnetonstream.local=false
```

首条命令使用独立副本，固定同一红包查询、JSON、数据库、驱动与 API 依赖。base 仅安装基础查询，ws 增加 WS 组件，typed 增加两份配置、联合校验与事件订阅。清理消费模块后计时到 Release 链接完成，再改动一次就绪响应、重新链接并核对摘要变化。计时包含 Gradle 调用，未清理框架及工具链缓存。

使用改动前制品轮换顺序运行三轮，每次进程预热 100 次，再串行新建连接查询 1,000 次。逐请求校验结果，每 100 次取一次 RSS，退出前检查端口及数据库连接。原始 JSON 存放在应用 build/payment-cost 下，重复运行前另存。仅用于评估可选装配对查询的影响。第二条命令另验真实双库事件及支付文档，不能从查询吞吐推断事件投递或 WS 帧吞吐。

### B7 分阶段基线

同一 PAYMENT_COST 命令通过 phases.gradle 监听根构建的任务完成事件。每组各做一次清理后构建与一次单行变更重建。对消费模块的 kspKotlin、compileKotlin 和 linkReleaseExecutable 要求各执行一次，命中缓存、缺失或重复均拒绝记录。Gradle 总耗时另计，包含配置、依赖和调度。不要用总耗时减去任务耗时来估计启动。

全部成功后查看 build/payment-cost/目标/phases.json。phasesMs 按任务记毫秒，clean 和 incremental 单位为秒。firstPaymentMs 从创建原生进程前计到首个校验通过的真实查询，包含就绪轮询。每组记录三个样本、中位数和最大值。运行期使用清理后构建的产物，变更后仅检查摘要确实变化。该命令不验证开发态热重启或无 JVM 镜像。

### B7 支付 Debug 增量与重启

在应用根目录设置 N 为框架仓库绝对路径，沿用上面的 PostgreSQL 和 Redis 测试环境。

```bash
PAYMENT_DEBUG=1 bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false --max-workers=3
# 本机 Native 工具链支持时，单独测 Gradle 配置缓存
PAYMENT_DEBUG=1 bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false --max-workers=3 --configuration-cache
# 固定其他参数，分别测 Native 增量链接和常规链接。两组的日志和摘要分目录保存。
for mode in true false; do
  PAYMENT_DEBUG=1 bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false --max-workers=3 --configuration-cache -Pkotlin.incremental.native=$mode || exit 1
done
# 固定已验证的同一二进制，轮换对比检查、配置缓存检查、直接重启
PAYMENT_DEBUG=1 PAYMENT_RESTART=1 bash tests/typed/check.sh "$N" --include-build "$N" -Pnetonstream.local=false --max-workers=3
```

仅支持 Unix 主机，不能同时启用 PAYMENT_COST。临时复制支付样本和 finance 源码，关闭 Gradle build cache，保留依赖和 daemon。每轮先清理 API 和消费模块，再依次构建原版、改状态值、改 API 的 SerialName、原样重启、清理后重建修改版。共五轮。清理命令不计时。只改业务时 API 的 KSP 与编译必须复用，改 DTO 时两模块必须执行，无变更时两模块和链接都必须复用且二进制摘要不变。

每次新进程查询真实支付记录，校验完整 data 和停机回收。build/payment-debug/目标/feedback.json 保存工具链、依赖锁摘要、各任务状态和时间、启动到首个正确响应、总反馈耗时和停机时间。总反馈含 Gradle 检查，不含停机。报告中的锁摘要标识应用基线，使用 include-build 时应另外记录框架工作树版本。

启用配置缓存时，首轮 clean 后的 24 次构建均须实际复用配置，样本记录 configurationCacheReused。仍禁用任务产物缓存并核对 KSP、编译、链接的执行状态。仅在固定工具链与源码的隔离目录比较，切换框架或构建脚本后重新起一轮。

显式设置 `-Pkotlin.incremental.native` 时，报告保存在目标目录下的 incremental 或 baseline 子目录，记录 nativeIncrementalRequested。各场景的 medianLinkMs 只统计实际执行的 Debug 链接任务，linkRuns 为执行次数。无改动重启应为 0 次，耗时为 null。对比时保留 clean 和 rebuild 样本，避免把首次填充缓存的代价漏掉。此开关只建议连续编辑时按需启用，不全局改变 Release、CI 或跨编译设置。

PAYMENT_RESTART 对照模式先预热两种配置并验证支付结果，再在同一临时副本中交替运行三种方式各五次。每次校验可执行文件 SHA-256、真实响应与停机状态，结果单独保存至 restart.json。direct 仅复启本轮刚验证的制品，不用于源码编辑后的更新检测。

### Koris 可选验收

在应用根目录运行以下命令，按实际位置替换三个路径。

```sh
python3 -B tests/typed/koris/check.py ../neton ../../Neton/koris-kotlin ../../privchat/koris/target/debug/koris
```

只在支付验收中启用 `-Ppayment.koris=true` 及 SDK composite build。默认和 Windows 路径保持本地配置，不要求安装控制面。Koris 和 PostgreSQL 都使用独立临时目录和回环端口。测试使用已发布的 Neton，在同一会话验证发布、旧版本 CAS 拒绝、Watch 通知、配置校验和回退、实际服务发现与撤销。原有红包、转账、事务回滚、Outbox/Inbox 重放与恢复断言保持启用。测试使用 SDK 的固定数据前缀。

typed-contract 在 main 推送和手动运行时始终检出 privchat/koris-kotlin 的固定提交。应用生产依赖锁不包含此测试专用 SDK。
