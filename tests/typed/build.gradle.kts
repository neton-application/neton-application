plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

repositories { mavenCentral() }

// Compile the actual payment query and its DTO dependencies, without changing distribution pins.
val payment = projectDir.resolve("../../../neton-application-module-payment/src/commonMain/kotlin")
val paymentSources = tasks.register<Sync>("paymentSources") {
    from(payment) {
        include("logic/MoneyMessageDelivery.kt", "model/MoneyTransferOrder.kt", "model/RedPacketOrder.kt")
    }
    into(layout.buildDirectory.dir("payment"))
}

kotlin {
    macosArm64 {
        binaries.executable {
            entryPoint = "contract.main"
            linkerOpts("-L${project(":neton-core").file("build/nativeInterop/macosArm64").absolutePath}", "-lenv")
            linkTaskProvider.configure { dependsOn(":neton-core:archivePosixEnvMacosArm64") }
        }
        compilations.getByName("main").defaultSourceSet.kotlin.srcDir(paymentSources)
    }
    sourceSets.commonMain.dependencies {
        implementation(project(":downstream-contract:api"))
        implementation(project(":neton-core"))
        implementation(project(":neton-routing"))
        implementation(project(":neton-http"))
        implementation(project(":neton-doc"))
        implementation(project(":neton-database"))
        implementation(project(":neton-durable"))
        implementation(libs.kotlinx.serialization.json)
        implementation(libs.kotlinx.coroutines.core)
    }
}
dependencies { add("kspMacosArm64", project(":neton-ksp")) }
ksp {
    arg("neton.application", "true")
    arg("neton.contractMetadata", "true")
    arg("neton.doc.includeKDoc", providers.gradleProperty("docKDoc").orElse("false").get())
}
