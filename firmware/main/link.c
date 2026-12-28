// Include header file
#include <math.h>
#include <stdbool.h>
#include <string.h>
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "link.h"

// Macro definition
#define LINK_LED_GPIO           2
#define LINK_SUBCARRIER_NUM     64
// Only these subcarriers carry a signal: 2 to 26 and 38 to 63
#define LINK_LOW_FIRST          2
#define LINK_LOW_LAST           26
#define LINK_HIGH_FIRST         38
#define LINK_USED_NUM           51
#define LINK_HALF_BAND_NUM      (LINK_BAND_NUM / 2)
#define LINK_SETTLE_PKT_NUM     50
#define LINK_CALIB_PKT_NUM      250
#define LINK_MEAN_FACTOR        0.05f
#define LINK_SMOOTH_FACTOR      0.08f
#define LINK_ADAPT_FACTOR       0.001f
#define LINK_LED_RATIO          2.0f    // LED on above this
#define LINK_HOLD_TIME_MS       700

// Structure and enum declaration
typedef struct
{
    float_t fMeanAmp[LINK_SUBCARRIER_NUM];
    float_t fAmpSum[LINK_BAND_NUM];     // Sums since the last report
    float_t fMoveSum[LINK_BAND_NUM];
    float_t fRssiSum;
    uint16_t uSumCnt;
    float_t fScore;                     // Only used for the LED
    float_t fQuiet;
    uint32_t uPktCnt;
} LinkState_t;

// Global variable
static const char *pgscTag = "link";
static LinkState_t gstxLink[LINK_NODE_NUM];
static portMUX_TYPE gsxLinkLock = portMUX_INITIALIZER_UNLOCKED;
static volatile uint32_t gsuLastMotionTick;
static volatile bool gsbMotionSeen;

// Extern variable and function

// Function declaration
static uint8_t uLinkBand(uint16_t uIdx);
static uint8_t uLinkBandSize(uint8_t uBand);
static void vLinkLed(LinkState_t *pstxLink, float_t fMove, uint8_t uFrom);
static void vLinkLedTask(void *pvArg);

// Function definition
void vLinkInit(void)
{
    ESP_ERROR_CHECK(gpio_reset_pin(LINK_LED_GPIO));
    ESP_ERROR_CHECK(gpio_set_direction(LINK_LED_GPIO, GPIO_MODE_OUTPUT));
    xTaskCreate(vLinkLedTask, "link_led", 2048, NULL, 4, NULL);
}

void vLinkUpdate(uint8_t uFrom, const int8_t *piCsiBuf, uint16_t uLen,
                 int8_t iRssi)
{
    LinkState_t *tpstxLink = &gstxLink[uFrom];
    float_t tfAmp[LINK_SUBCARRIER_NUM] = {0};
    float_t tfBandAmp[LINK_BAND_NUM] = {0};
    float_t tfBandMove[LINK_BAND_NUM] = {0};
    float_t tfSum = 0.0f;
    float_t tfMove = 0.0f;

    if (uLen < (LINK_SUBCARRIER_NUM * 2))
    {
        return;
    }

    for (uint16_t tuIdx = LINK_LOW_FIRST; tuIdx < LINK_SUBCARRIER_NUM; tuIdx++)
    {
        if ((tuIdx <= LINK_LOW_LAST) || (tuIdx >= LINK_HIGH_FIRST))
        {
            float_t tfImag = (float_t)piCsiBuf[2 * tuIdx];
            float_t tfReal = (float_t)piCsiBuf[(2 * tuIdx) + 1];

            // The true size does not change with the phase of the packet
            tfAmp[tuIdx] = sqrtf((tfReal * tfReal) + (tfImag * tfImag));
            tfSum += tfAmp[tuIdx];
        }
    }

    if (tfSum <= 0.0f)
    {
        return;
    }

    for (uint16_t tuIdx = LINK_LOW_FIRST; tuIdx < LINK_SUBCARRIER_NUM; tuIdx++)
    {
        if ((tuIdx <= LINK_LOW_LAST) || (tuIdx >= LINK_HIGH_FIRST))
        {
            uint8_t tuBand = uLinkBand(tuIdx);
            float_t tfDelta;

            // Average becomes 1, which removes the receiver's own gain
            tfAmp[tuIdx] *= (float_t)LINK_USED_NUM / tfSum;
            if (tpstxLink->uPktCnt == 0)
            {
                tpstxLink->fMeanAmp[tuIdx] = tfAmp[tuIdx];
            }
            tfDelta = tfAmp[tuIdx] - tpstxLink->fMeanAmp[tuIdx];
            tpstxLink->fMeanAmp[tuIdx] += LINK_MEAN_FACTOR * tfDelta;
            tfBandAmp[tuBand] += tfAmp[tuIdx];
            tfBandMove[tuBand] += tfDelta * tfDelta;
            tfMove += tfDelta * tfDelta;
        }
    }
    tpstxLink->uPktCnt++;

    if (tpstxLink->uPktCnt > LINK_SETTLE_PKT_NUM)
    {
        taskENTER_CRITICAL(&gsxLinkLock);
        for (uint8_t tuBand = 0; tuBand < LINK_BAND_NUM; tuBand++)
        {
            tpstxLink->fAmpSum[tuBand] += tfBandAmp[tuBand];
            tpstxLink->fMoveSum[tuBand] += tfBandMove[tuBand];
        }
        tpstxLink->fRssiSum += (float_t)iRssi;
        tpstxLink->uSumCnt++;
        taskEXIT_CRITICAL(&gsxLinkLock);
        vLinkLed(tpstxLink, sqrtf(tfMove / LINK_USED_NUM), uFrom);
    }
}

void vLinkTake(uint8_t uFrom, LinkReport_t *pstxReport)
{
    LinkState_t *tpstxLink = &gstxLink[uFrom];
    float_t tfAmpSum[LINK_BAND_NUM];
    float_t tfMoveSum[LINK_BAND_NUM];
    float_t tfRssi;

    taskENTER_CRITICAL(&gsxLinkLock);
    memcpy(tfAmpSum, tpstxLink->fAmpSum, sizeof(tfAmpSum));
    memcpy(tfMoveSum, tpstxLink->fMoveSum, sizeof(tfMoveSum));
    tfRssi = tpstxLink->fRssiSum;
    pstxReport->uPktCnt = tpstxLink->uSumCnt;
    memset(tpstxLink->fAmpSum, 0, sizeof(tpstxLink->fAmpSum));
    memset(tpstxLink->fMoveSum, 0, sizeof(tpstxLink->fMoveSum));
    tpstxLink->fRssiSum = 0.0f;
    tpstxLink->uSumCnt = 0;
    taskEXIT_CRITICAL(&gsxLinkLock);

    for (uint8_t tuBand = 0; tuBand < LINK_BAND_NUM; tuBand++)
    {
        pstxReport->fLevel[tuBand] = 0.0f;
        pstxReport->fMotion[tuBand] = 0.0f;
        if (pstxReport->uPktCnt > 0)
        {
            float_t tfCnt = (float_t)pstxReport->uPktCnt *
                            (float_t)uLinkBandSize(tuBand);

            pstxReport->fLevel[tuBand] =
                (tfRssi / (float_t)pstxReport->uPktCnt) +
                (20.0f * log10f((tfAmpSum[tuBand] / tfCnt) + 0.001f));
            pstxReport->fMotion[tuBand] =
                1000.0f * sqrtf(tfMoveSum[tuBand] / tfCnt);
        }
    }
}

// Four bands below the centre of the channel and four above it
static uint8_t uLinkBand(uint16_t uIdx)
{
    uint16_t tuBand;

    if (uIdx <= LINK_LOW_LAST)
    {
        tuBand = ((uIdx - LINK_LOW_FIRST) * LINK_HALF_BAND_NUM) /
                 (LINK_LOW_LAST - LINK_LOW_FIRST + 1);
    }
    else
    {
        tuBand = LINK_HALF_BAND_NUM +
                 (((uIdx - LINK_HIGH_FIRST) * LINK_HALF_BAND_NUM) /
                  (LINK_SUBCARRIER_NUM - LINK_HIGH_FIRST));
    }

    return (uint8_t)tuBand;
}

static uint8_t uLinkBandSize(uint8_t uBand)
{
    uint8_t tuCnt = 0;

    for (uint16_t tuIdx = LINK_LOW_FIRST; tuIdx < LINK_SUBCARRIER_NUM; tuIdx++)
    {
        if (((tuIdx <= LINK_LOW_LAST) || (tuIdx >= LINK_HIGH_FIRST)) &&
            (uLinkBand(tuIdx) == uBand))
        {
            tuCnt++;
        }
    }

    return tuCnt;
}

// The LED only shows that something moved; the laptop finds out where
static void vLinkLed(LinkState_t *pstxLink, float_t fMove, uint8_t uFrom)
{
    uint32_t tuCnt = pstxLink->uPktCnt - LINK_SETTLE_PKT_NUM;

    pstxLink->fScore += LINK_SMOOTH_FACTOR * (fMove - pstxLink->fScore);

    if (tuCnt <= LINK_CALIB_PKT_NUM)
    {
        pstxLink->fQuiet += fMove / LINK_CALIB_PKT_NUM;
        if (tuCnt == LINK_CALIB_PKT_NUM)
        {
            ESP_LOGI(pgscTag, "Hearing node %c", 'A' + uFrom);
        }
    }
    else if (pstxLink->fScore > (LINK_LED_RATIO * pstxLink->fQuiet))
    {
        gsuLastMotionTick = xTaskGetTickCount();
        gsbMotionSeen = true;
        // Slowly accept a lasting change, so the LED cannot stay on forever
        pstxLink->fQuiet += (LINK_ADAPT_FACTOR / 4.0f) *
                            (pstxLink->fScore - pstxLink->fQuiet);
    }
    else
    {
        pstxLink->fQuiet += LINK_ADAPT_FACTOR *
                            (pstxLink->fScore - pstxLink->fQuiet);
    }
}

static void vLinkLedTask(void *pvArg)
{
    while (1)
    {
        bool tbOn = gsbMotionSeen &&
                    ((xTaskGetTickCount() - gsuLastMotionTick) <
                     pdMS_TO_TICKS(LINK_HOLD_TIME_MS));

        gpio_set_level(LINK_LED_GPIO, tbOn);
        vTaskDelay(pdMS_TO_TICKS(50));
    }
}
