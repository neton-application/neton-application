pluginManagement {
    repositories {
        gradlePluginPortal()
        mavenCentral()
        google()
    }
}

rootProject.name = "neton-application"

// 框架依赖（composite build）
includeBuild(file("../neton").canonicalFile)
includeBuild("../geolite4k")
// 套件基础契约（infra / account 实现与使用 contract.core.IpRegionResolver 等端口）
// 直接依赖 Neton 的源码库与应用使用同一 Kotlin/Native ABI。
include(":application-contract")
project(":application-contract").projectDir = file("../neton-application-contract")

// module-cs 经它访问 PrivChat service API（独立库，非 application module）
val publicWebSocketAcceptance = providers.gradleProperty("neton.publicWebSocketAcceptance").orNull == "true"
if (!publicWebSocketAcceptance) {
    include(":privchat-service-client")
    project(":privchat-service-client").projectDir = file("../../privchat/privchat-service-client")
}

// Canonical sibling repositories are assembled as source subprojects here.
// Each repository keeps its own settings.gradle.kts and remains independently buildable.
// application 仅做装配 —— 所有模块（含 system/infra 核心）都是独立 canonical 仓。
include(":module-system")
project(":module-system").projectDir = file("../neton-application-module-system")
include(":module-infra")
project(":module-infra").projectDir = file("../neton-application-module-infra")
include(":module-account")
project(":module-account").projectDir = file("../neton-application-module-account")
include(":module-member")
project(":module-member").projectDir = file("../neton-application-module-member")
include(":module-payment")
project(":module-payment").projectDir = file("../neton-application-module-payment")
include(":module-platform")
project(":module-platform").projectDir = file("../neton-application-module-platform")
if (!publicWebSocketAcceptance) {
    include(":module-cs")
    project(":module-cs").projectDir = file("../neton-application-module-cs")
}

// 应用入口
include(":application")

// msgtrans supports macOS and Linux. Use -Pneton.pulse=false for a Windows cross-build.
val pulseEnabled = providers.gradleProperty("neton.pulse").orNull?.toBooleanStrict()
    ?: !System.getProperty("os.name").startsWith("Windows")
if (pulseEnabled && !publicWebSocketAcceptance) {
    include(":module-pulse")
    project(":module-pulse").projectDir = file("../neton-application-module-pulse")
    val msgtrans = file("../neton").canonicalFile.resolveSibling("msgtrans-kotlin")
    if (msgtrans.isDirectory && !providers.gradleProperty("msgtrans.sourcesDir").isPresent) {
        includeBuild(msgtrans)
    }
}

val localOpenSsl = file("../neton").canonicalFile.resolveSibling("openssl-kotlin")
if (localOpenSsl.isDirectory && providers.gradleProperty("netonstream.local").orNull != "false" &&
    providers.gradleProperty("netonstream.local.openssl").orNull == null) {
    includeBuild(localOpenSsl)
}
