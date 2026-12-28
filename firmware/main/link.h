#ifndef LINK_H
#define LINK_H

// Include header file
#include <math.h>
#include <stdint.h>

// Macro definition
#define LINK_NODE_NUM           5
#define LINK_BAND_NUM           8

// Structure and enum declaration
typedef struct
{
    uint16_t uPktCnt;               // Packets heard since the last report
    float_t fLevel[LINK_BAND_NUM];  // Strength of each frequency band, dB
    float_t fMotion[LINK_BAND_NUM]; // Flicker of each band, in 0.1 percent
} LinkReport_t;

// Function declaration
void vLinkInit(void);
void vLinkUpdate(uint8_t uFrom, const int8_t *piCsiBuf, uint16_t uLen,
                 int8_t iRssi);
// Gives the average since the last call; uPktCnt is 0 if nothing was heard
void vLinkTake(uint8_t uFrom, LinkReport_t *pstxReport);

#endif // LINK_H
