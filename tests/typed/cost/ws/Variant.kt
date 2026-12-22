@file:OptIn(neton.websocket.spi.ExperimentalWebSocketEngineApi::class)

package contract

import neton.websocket.websocket

fun neton.core.Neton.LaunchBuilder.installVariant() {
    websocket {}
}
