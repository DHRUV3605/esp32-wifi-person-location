// Include header file
#include <stdio.h>
#include <string.h>
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "app_conf.h"
#include "link.h"
#include "report.h"

// Macro definition
#define REPORT_PERIOD_MS        200
#define REPORT_BODY_SIZE        768
#define REPORT_IP_SIZE          16

// Global variable
static const char *pgscTag = "report";

// Extern variable and function

// Function declaration
static void vReportTask(void *pvArg);

// Function definition
void vReportInit(void)
{
    xTaskCreate(vReportTask, "report", 8192, NULL, 3, NULL);
}

// Sends the node, then "from packets level0..7 motion0..7" for each link.
// UDP does not wait for a reply, so one lost report cannot hold up the next.
static void vReportTask(void *pvArg)
{
    struct sockaddr_in txAddr = {0};
    char tcIp[REPORT_IP_SIZE] = {0};
    char tcBody[REPORT_BODY_SIZE];
    int tiPort = 0;
    int tiSock;
    TickType_t tuWake;

    // The laptop address is taken from SERVER_URL, "http://ip:port/report"
    if (sscanf(SERVER_URL, "http://%15[0-9.]:%d", tcIp, &tiPort) != 2)
    {
        ESP_LOGE(pgscTag, "SERVER_URL is not like http://192.168.0.2:8000/");
        vTaskDelete(NULL);
    }

    txAddr.sin_family = AF_INET;
    txAddr.sin_port = htons((uint16_t)tiPort);
    txAddr.sin_addr.s_addr = inet_addr(tcIp);

    tiSock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    if (tiSock < 0)
    {
        ESP_LOGE(pgscTag, "Could not open a socket");
        vTaskDelete(NULL);
    }

    ESP_LOGI(pgscTag, "Sending reports to %s port %d", tcIp, tiPort);
    tuWake = xTaskGetTickCount();

    while (1)
    {
        int32_t tiLen = snprintf(tcBody, sizeof(tcBody), "%d", NODE_ID);

        for (uint8_t tuIdx = 0; tuIdx < LINK_NODE_NUM; tuIdx++)
        {
            LinkReport_t txReport;

            if (tuIdx == NODE_ID)
            {
                continue;
            }
            vLinkTake(tuIdx, &txReport);
            tiLen += snprintf(&tcBody[tiLen], sizeof(tcBody) - tiLen,
                              " %d %d", tuIdx, txReport.uPktCnt);
            for (uint8_t tuBand = 0; tuBand < LINK_BAND_NUM; tuBand++)
            {
                tiLen += snprintf(&tcBody[tiLen], sizeof(tcBody) - tiLen,
                                  " %.1f", (double)txReport.fLevel[tuBand]);
            }
            for (uint8_t tuBand = 0; tuBand < LINK_BAND_NUM; tuBand++)
            {
                tiLen += snprintf(&tcBody[tiLen], sizeof(tcBody) - tiLen,
                                  " %.1f", (double)txReport.fMotion[tuBand]);
            }
        }

        // An error here only means this one report is lost
        (void)sendto(tiSock, tcBody, (size_t)tiLen, 0,
                     (struct sockaddr *)&txAddr, sizeof(txAddr));

        vTaskDelayUntil(&tuWake, pdMS_TO_TICKS(REPORT_PERIOD_MS));
    }
}
