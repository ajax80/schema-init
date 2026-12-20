#include "etc_hostname.h"
#include <assert.h>
#include <stdio.h>

static void ok(const char *text, const char *want) {
    char out[ETC_HOSTNAME_MAX + 1];
    assert(etc_hostname_parse(text, out) == 1);
    assert(strcmp(out, want) == 0);
}

static void no(const char *text, int rc) {
    char out[ETC_HOSTNAME_MAX + 1] = "junk";
    assert(etc_hostname_parse(text, out) == rc);
    assert(out[0] == '\0');
}

static void karg(const char *cmdline, int rc, const char *want) {
    char out[ETC_HOSTNAME_MAX + 1] = "junk";
    assert(etc_hostname_karg(cmdline, out) == rc);
    assert(strcmp(out, want) == 0);
}

int main(void) {
    char max[ETC_HOSTNAME_MAX + 2];

    ok("eli\n", "eli");
    ok("eli", "eli");
    ok("eli\r\n", "eli");
    ok("  eli.lan \t\nsecond\n", "eli.lan");
    ok("# set by the installer\n\n  # again\nmy-box_2\n", "my-box_2");

    no("", 0);
    no("\n \n", 0);
    no("# only a comment", 0);
    no("two words\n", -1);
    no("caf\xc3\xa9\n", -1);
    no("a/b\n", -1);
    no("node-????\n", -1);
    no("-x\n", -1);
    no(".x\n", -1);

    memset(max, 'a', sizeof max);
    max[ETC_HOSTNAME_MAX] = '\0';
    ok(max, max);
    max[ETC_HOSTNAME_MAX] = 'a';
    max[ETC_HOSTNAME_MAX + 1] = '\0';
    no(max, -1);

    karg("ro quiet\n", 0, "");
    karg("ro systemd.hostname=rescue1 quiet\n", 1, "rescue1");
    karg("systemd.hostname=a systemd.hostname=b\n", 1, "b");
    karg("systemd.hostname=\"rescue1\"\n", 1, "rescue1");
    karg("hostname=kernel xsystemd.hostname=no\n", 0, "");
    karg("systemd.hostname=a/b\n", -1, "");
    karg("systemd.hostname=\n", 0, "");

    printf("test_etc_hostname: ok\n");
    return 0;
}
