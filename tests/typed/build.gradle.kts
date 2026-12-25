plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

repositories { mavenCentral() }

// Compile the actual payment query and its DTO dependencies, without changing distribution pins.
val payment = projectDir.resolve("../../../neton-application-module-finance/src/commonMain/kotlin")
val paymentSources = tasks.register<Sync>("paymentSources") {
    from(payment) {
        include("logic/MoneyMessageDelivery.kt", "model/MoneyTransferOrder.kt", "model/RedPacketOrder.kt")
    }
    into(layout.buildDirectory.dir("payment"))
}

val useKoris = providers.gradleProperty("payment.koris").orNull == "true"
val costMode = providers.gradleProperty("payment.cost").orNull
require(costMode == null || costMode in setOf("base", "ws", "typed"))

kotlin {
    val host = when (System.getProperty("os.name")) {
        "Mac OS X" -> macosArm64()
        "Linux" -> linuxX64()
        else -> {
            require(System.getProperty("os.name").startsWith("Windows"))
            mingwX64()
        }
    }
    project.dependencies.add("ksp" + host.name.replaceFirstChar { it.uppercaseChar() }, "com.netonstream:neton-ksp")
    host.compilations.getByName("main").defaultSourceSet.kotlin.apply {
        if (costMode == null) {
            srcDir("src/nativeMain/kotlin")
            srcDir(if (useKoris) "koris" else "local")
        }
        else srcDirs("cost/common", "cost/$costMode")
    }
    host.apply {
        binaries.executable {
            entryPoint = "contract.main"
        }
        compilations.getByName("main").defaultSourceSet.kotlin.srcDir(paymentSources)
    }
    sourceSets.commonMain.dependencies {
        if (useKoris && costMode == null) implementation("org.privchat:koris-kotlin:0.1.0-SNAPSHOT")
        implementation(project(":downstream-contract:api"))
        implementation("com.netonstream:neton-core")
        implementation("com.netonstream:neton-routing")
        implementation("com.netonstream:neton-http")
        if (costMode == null) implementation("com.netonstream:neton-doc")
        if (costMode == "ws") implementation("com.netonstream:neton-websocket")
        implementation("com.netonstream:neton-database")
        implementation("com.netonstream:neton-durable")
        implementation(libs.kotlinx.serialization.json)
        implementation(libs.kotlinx.coroutines.core)
    }
}
ksp {
    arg("neton.application", "true")
    arg("neton.contractMetadata", "true")
    arg("neton.doc.includeKDoc", providers.gradleProperty("docKDoc").orElse("false").get())
}
