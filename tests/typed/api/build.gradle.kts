plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

repositories { mavenCentral() }
kotlin {
    macosArm64()
    sourceSets.commonMain.dependencies {
        api(project(":neton-core"))
        implementation(project(":neton-http"))
        implementation(project(":neton-durable"))
        implementation(libs.kotlinx.serialization.json)
    }
}
dependencies { add("kspMacosArm64", project(":neton-ksp")) }
