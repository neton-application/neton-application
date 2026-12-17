import org.jetbrains.kotlin.gradle.dsl.KotlinMultiplatformExtension
import org.jetbrains.kotlin.gradle.plugin.mpp.KotlinNativeTarget

plugins {
    alias(libs.plugins.kotlin.multiplatform) apply false
    alias(libs.plugins.kotlin.serialization) apply false
    alias(libs.plugins.ksp) apply false
}

// Kotlin 版本下限 2.5.0：低于它（包括 2.5.0 的 Beta / RC）直接拒绝编译。
// Neton 各仓走同一条 Kotlin 线 —— 混用时 K/N klib 与 KSP 产物会以很难看懂的方式失败。
run {
    val required = KotlinVersion(2, 5, 0)
    val actual = org.jetbrains.kotlin.gradle.plugin.getKotlinPluginVersion(logger)
    val parts = actual.substringBefore('-').split('.').map { it.toIntOrNull() ?: 0 } + listOf(0, 0, 0)
    val parsed = KotlinVersion(parts[0], parts[1], parts[2])
    require(parsed > required || (parsed == required && '-' !in actual)) {
        "Kotlin $actual is below the required minimum $required. Upgrade the Kotlin Gradle plugin."
    }
}

val netonVersion = providers.gradleProperty("netonVersion").get()

subprojects {
    group = "com.netonstream.app"
    version = "1.0.0"

    if (name == "privchat-service-client") repositories { mavenCentral() }

    // Standalone modules still add the source build's libenv. Published posixenv KLIBs embed it.
    afterEvaluate {
        extensions.findByType<KotlinMultiplatformExtension>()?.targets
            ?.withType<KotlinNativeTarget>()?.configureEach {
                binaries.configureEach {
                    val sourcePaths = linkerOpts.filter {
                        it.startsWith("-L") && "/neton-core/build/nativeInterop/" in it.replace('\\', '/')
                    }
                    if (sourcePaths.isNotEmpty()) linkerOpts.removeAll(sourcePaths + "-lenv")
                }
            }
    }

    configurations.configureEach {
        // Include processor classpaths, which do not inherit commonMain BOM constraints.
        resolutionStrategy.eachDependency {
            if (requested.group == "com.netonstream" && (requested.name == "neton" || requested.name.startsWith("neton-"))) {
                useVersion(netonVersion)
            }
        }
        resolutionStrategy.dependencySubstitution {
            substitute(module("com.netonstream.app:application-contract")).using(project(":application-contract"))
            if (rootProject.findProject(":privchat-service-client") != null) {
                substitute(module("com.netonstream:privchat-service-client")).using(project(":privchat-service-client"))
            }
            substitute(module("com.netonstream.app:module-system")).using(project(":module-system"))
            substitute(module("com.netonstream.app:module-infra")).using(project(":module-infra"))
            substitute(module("com.netonstream.app:module-account")).using(project(":module-account"))
            substitute(module("com.netonstream.app:module-member")).using(project(":module-member"))
            substitute(module("com.netonstream.app:module-payment")).using(project(":module-payment"))
            substitute(module("com.netonstream.app:module-platform")).using(project(":module-platform"))
            if (rootProject.findProject(":module-cs") != null) {
                substitute(module("com.netonstream.app:module-cs")).using(project(":module-cs"))
            }
        }
    }
}
