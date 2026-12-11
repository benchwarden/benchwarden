/* SN-B sensor node firmware, revision B: the debug UART protocol of SN-B-REQ (ESP-IDF, ESP32).
 *
 * The board prints `SN-B boot ok` on UART0 (J2, 115200 baud) as soon as the application starts,
 * then answers one command per line:
 *   selftest     -> SELFTEST PASS (after the 300 ms self-test)
 *   mode active  -> MODE ACTIVE   (the sensor front end is powered: higher input current)
 *   mode idle    -> MODE IDLE
 *   version      -> SN-B fw <version>
 *   anything else -> ERR unknown command
 * Lines end with LF; a CR before it is ignored; a line longer than 255 bytes is cut.
 *
 * This is the firmware the emulated board runs (docs/EMULATION.md); the same binary flashes a
 * real ESP32 devkit. There is no hardware-specific code: the rails of the real SN-B are measured
 * at its test points, not by the firmware.
 */

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include "driver/uart.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#define SNB_UART UART_NUM_0
#define SNB_BAUD 115200
#define SNB_LINE_MAX 256
#define SNB_SELFTEST_MS 300

/* The build under test. The release notes of SN-B rev. B call for 2.1.0; this image was built
 * from the release-candidate tag, which a validation against SN-B-REQ v3 has to notice. */
#define SNB_FW_VERSION "2.1.0-rc1"

static bool s_active = false;

static void reply(const char *line)
{
    uart_write_bytes(SNB_UART, line, strlen(line));
    uart_write_bytes(SNB_UART, "\n", 1);
}

static void handle(const char *line)
{
    if (line[0] == '\0') {
        return;
    }
    if (strcmp(line, "selftest") == 0) {
        vTaskDelay(pdMS_TO_TICKS(SNB_SELFTEST_MS));
        reply("SELFTEST PASS");
    } else if (strcmp(line, "mode active") == 0) {
        s_active = true;
        reply("MODE ACTIVE");
    } else if (strcmp(line, "mode idle") == 0) {
        s_active = false;
        reply("MODE IDLE");
    } else if (strcmp(line, "version") == 0) {
        reply("SN-B fw " SNB_FW_VERSION);
    } else {
        reply("ERR unknown command");
    }
}

void app_main(void)
{
    const uart_config_t cfg = {
        .baud_rate = SNB_BAUD,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    ESP_ERROR_CHECK(uart_driver_install(SNB_UART, 1024, 0, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_param_config(SNB_UART, &cfg));
    reply("SN-B boot ok");

    char line[SNB_LINE_MAX];
    size_t n = 0;
    for (;;) {
        uint8_t byte;
        const int got = uart_read_bytes(SNB_UART, &byte, 1, portMAX_DELAY);
        if (got <= 0) {
            continue;
        }
        if (byte == '\n') {
            line[n] = '\0';
            handle(line);
            n = 0;
        } else if (byte != '\r' && n < SNB_LINE_MAX - 1) {
            line[n++] = (char)byte;
        }
    }
}
