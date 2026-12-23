/* Preloaded into the FFmpeg of a file check on an Intel GPU (media_preview_generator/integrity/decode.py).
 *
 * The driver reports a damaged frame only to whoever waits for that frame, and FFmpeg waits only when it copies the
 * frame to memory, which keeps a CPU core busy for nothing. This waits for every frame a few frames after it was sent,
 * so the GPU never runs dry and the frames stay on it.
 *
 * FFmpeg ends the whole decode at the first damaged frame; this writes a line for it and lets FFmpeg go on. Any other
 * failure says nothing about the file: it ends FFmpeg, and the file goes to the CPU.
 *
 * It also tells FFmpeg that the GPU plays only H.264 and HEVC, so FFmpeg decodes the rest on the CPU: the driver reports
 * damage in healthy WMV files.
 *
 * One decode per process and one thread sending frames, as in the check's FFmpeg.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <unistd.h>

#define DECODING_ERROR 0x17 /* VA_STATUS_ERROR_DECODING_ERROR */
#define BEHIND 4

static unsigned int sending;
static unsigned int sent[BEHIND]; /* oldest first */
static int count;

static int wait_for(void *display, unsigned int surface) {
    static int (*real)(void *, unsigned int);
    if (!real) real = (int (*)(void *, unsigned int))dlsym(RTLD_NEXT, "vaSyncSurface");
    int status = real(display, surface);
    if (status != DECODING_ERROR) return status;
    fputs("[vacheck] [error] damaged frame\n", stderr);
    return 0;
}

static void wait_for_oldest(void *display) {
    unsigned int surface = sent[0];
    count--;
    for (int i = 0; i < count; i++) sent[i] = sent[i + 1];
    int status = wait_for(display, surface);
    if (!status) return;
    fprintf(stderr, "[vacheck] the driver failed: 0x%x\n", status);
    _exit(1);
}

static int is_checked(int profile) { /* the VAProfile numbers of H.264 and HEVC in va.h */
    return (profile >= 5 && profile <= 7) || profile == 13 || profile == 36 || profile == 17 || profile == 18 ||
           (profile >= 23 && profile <= 31) || profile == 34;
}

int vaQueryConfigProfiles(void *display, int *profiles, int *found) {
    static int (*real)(void *, int *, int *);
    if (!real) real = (int (*)(void *, int *, int *))dlsym(RTLD_NEXT, "vaQueryConfigProfiles");
    int status = real(display, profiles, found);
    if (status) return status;
    int kept = 0;
    for (int i = 0; i < *found; i++)
        if (is_checked(profiles[i])) profiles[kept++] = profiles[i];
    *found = kept;
    return 0;
}

int vaSyncSurface(void *display, unsigned int surface) { return wait_for(display, surface); }

int vaBeginPicture(void *display, unsigned int context, unsigned int surface) {
    static int (*real)(void *, unsigned int, unsigned int);
    if (!real) real = (int (*)(void *, unsigned int, unsigned int))dlsym(RTLD_NEXT, "vaBeginPicture");
    /* A surface used again forgets what happened to its last frame. */
    for (int i = 0; i < count; i++)
        if (sent[i] == surface) {
            for (int left = i + 1; left > 0; left--) wait_for_oldest(display);
            break;
        }
    sending = surface;
    return real(display, context, surface);
}

int vaEndPicture(void *display, unsigned int context) {
    static int (*real)(void *, unsigned int);
    if (!real) real = (int (*)(void *, unsigned int))dlsym(RTLD_NEXT, "vaEndPicture");
    int status = real(display, context);
    if (status) return status;
    if (count == BEHIND) wait_for_oldest(display);
    sent[count++] = sending;
    return 0;
}

int vaDestroyContext(void *display, unsigned int context) {
    static int (*real)(void *, unsigned int);
    if (!real) real = (int (*)(void *, unsigned int))dlsym(RTLD_NEXT, "vaDestroyContext");
    while (count) wait_for_oldest(display);
    return real(display, context);
}
