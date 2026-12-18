plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

repositories { mavenCentral() }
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
    host.compilations.getByName("main").defaultSourceSet.kotlin.srcDir("src/nativeMain/kotlin")
    sourceSets.commonMain.dependencies {
        api("com.netonstream:neton-core")
        implementation("com.netonstream:neton-http")
        implementation("com.netonstream:neton-durable")
        implementation(libs.kotlinx.serialization.json)
    }
}
