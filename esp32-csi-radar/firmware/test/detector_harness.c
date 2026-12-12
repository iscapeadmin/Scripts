/*
 * Runs firmware/main/detector.c on a PC against a recorded or simulated
 * CSI stream on stdin (the same "CSI,..." lines the ESP32 prints).
 *
 *   cc -O2 -I../main detector_harness.c ../main/detector.c -lm -o harness
 *   python3 ../../host/sim.py --seconds 90 | ./harness
 *
 * Prints one line per state change and a 1 Hz trace of the motion score.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "detector.h"

static const char *NAMES[] = { "CALIBRATING", "CLEAR", "MOTION" };

int main(int argc, char **argv)
{
    float k = argc > 1 ? strtof(argv[1], NULL) : 4.0f;
    detector_t d;
    det_init(&d, k, 10000, 3000);

    static char line[4096];
    unsigned last_trace = 0;
    while (fgets(line, sizeof(line), stdin)) {
        if (strncmp(line, "CSI,", 4) != 0) {
            continue;
        }
        unsigned ms; int rssi, ch, len, off = 0;
        if (sscanf(line, "CSI,%u,%d,%d,%d,%n", &ms, &rssi, &ch, &len, &off) != 4 || len < 128) {
            continue;
        }
        int8_t buf[128];
        char *p = line + off;
        for (int i = 0; i < 128; i++) {
            buf[i] = (int8_t)strtol(p, &p, 10);
        }
        if (det_update(&d, buf, 128, ms)) {
            printf("%7.2f s  -> %-11s motion=%.4f thr=%.4f\n", (ms - 1000) / 1000.0,
                   NAMES[d.state], d.motion, d.threshold);
        }
        if (ms - last_trace >= 1000) {
            last_trace = ms;
            printf("TRACE %.1f %s %.4f\n", (ms - 1000) / 1000.0, NAMES[d.state], d.motion);
        }
    }
    return 0;
}
