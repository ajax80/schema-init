#ifndef SCHEMA_VERIFY_H
#define SCHEMA_VERIFY_H

#include "verify_boot.h"
#include <stdio.h>

/* bls_dir NULL: grubenv's blsdir=; cmdline_txt NULL: the Pi's usual places; envblock_dev NULL: grubenv's device;
 * inspect: a stand-in for root_inspect's mount+chroot child (tests only) */
typedef struct {
    int quiet, accept, arming;
    const char *arming_id; /* the entry about to be armed; NULL: what grubenv names, else the newest */
    const char *state_dir, *grubenv, *bls_dir, *grubcfg, *fstab, *kmsg_path, *devdir;
    const char *esp, *cmdline_txt, *pi_init, *inspect;
    const char *envblock_dev; /* NULL: the device holding grubenv */
    const char *status_path;  /* NULL: no status file; schema-doctor reads the real run's */
} verify_opts_t;

/* blscfg's vercmp (rpm's rule); bls_sort orders entries as F44 blscfg's menu: by file name, newest
 * first; nonzero when two compare equal (GRUB refuses the second, so positions are not known) */
int bls_vercmp(const char *a, const char *b);
int bls_sort(bls_entry_t *ents, int n);
/* the real paths; a -DSCHEMA_VERIFY_TESTHOOKS build takes each from its SCHEMA_VERIFY_* variable */
void verify_opts_env(verify_opts_t *o);
/* 0 pass, 1 FAIL, 2 unaccepted CHANGE or lost baseline, 3 nothing worse than UNRESOLVED */
int verify_run(const verify_opts_t *o, FILE *out);

#endif
