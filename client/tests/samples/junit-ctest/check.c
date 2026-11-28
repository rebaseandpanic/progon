#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "pass";
    if (strcmp(mode, "fail") == 0) {
        printf("check.c:9: expected 4, got 3\n");
        return 1;
    }
    if (strcmp(mode, "crash") == 0) {
        raise(SIGSEGV);
    }
    if (strcmp(mode, "skip") == 0) {
        printf("not today\n");
        return 77;
    }
    if (strcmp(mode, "hang") == 0) {
        sleep(30);
    }
    printf("ok\n");
    return 0;
}
