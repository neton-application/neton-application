plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

repositories { mavenCentral() }
kotlin {
    macosArm64()
    sourceSets.commonMain.dependencies {
        api("com.netonstream:neton-core")
        implementation("com.netonstream:neton-http")
        implementation("com.netonstream:neton-durable")
        implementation(libs.kotlinx.serialization.json)
    }
}
dependencies { add("kspMacosArm64", "com.netonstream:neton-ksp") }
