#include "../sdbus_driver.h"
#include <assert.h>
#include <stdio.h>
#include <string.h>

static int g_ntrans;
static const sdbus_svctab *g_tab;
static const sdbus_policy *g_pol;
static sdbus_transition g_trans[8];
static void record_broadcast(void *ctx, sdbus_transition *t, int n) {
    (void)ctx;
    for (int i = 0; i < n && g_ntrans < 8; i++) g_trans[g_ntrans++] = t[i];
}

/* dispatch one call against conn c (in the singleton `all`); returns the reply
   demarshalled from c->out (which is reset first). */
static sdbus_msg do_call(sdbus_conn *c, sdbus_names *names, DBusMessage *call) {
    c->out_len = 0;
    g_ntrans = 0;
    if (c->unique) dbus_message_set_sender(call, c->unique);
    dbus_message_set_serial(call, 100);
    sdbus_msg cm; memset(&cm, 0, sizeof cm); cm.msg = call; cm.member = dbus_message_get_member(call);
    sdbus_conn *all[] = { c };
    int rc = sdbus_driver_dispatch(&cm, c, names, all, 1, g_tab, g_pol, record_broadcast, NULL);
    assert(rc == 0);
    sdbus_msg reply;
    int taken = sdbus_codec_take(c->out, c->out_len, &reply);
    assert(taken == c->out_len && taken > 0);
    return reply;
}

/* as do_call, against several conns; c is the caller */
static sdbus_msg do_call_in(sdbus_conn *c, sdbus_names *names, sdbus_conn **all, int n,
                            DBusMessage *call) {
    c->out_len = 0;
    if (c->unique) dbus_message_set_sender(call, c->unique);
    dbus_message_set_serial(call, 101);
    sdbus_msg cm; memset(&cm, 0, sizeof cm); cm.msg = call; cm.member = dbus_message_get_member(call);
    assert(sdbus_driver_dispatch(&cm, c, names, all, n, g_tab, g_pol, record_broadcast, NULL) == 0);
    sdbus_msg reply;
    int taken = sdbus_codec_take(c->out, c->out_len, &reply);
    assert(taken == c->out_len && taken > 0);
    return reply;
}

static DBusMessage *mkstats(const char *member) {
    return dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                        "org.freedesktop.DBus.Debug.Stats", member);
}

/* the uint32 under key in an a{sv} reply; -1 if absent */
static long dict_u32(sdbus_msg *m, const char *want) {
    DBusMessageIter it, arr, ent, var;
    if (!dbus_message_iter_init(m->msg, &it) || strcmp(dbus_message_get_signature(m->msg), "a{sv}")) return -1;
    dbus_message_iter_recurse(&it, &arr);
    for (; dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_DICT_ENTRY; dbus_message_iter_next(&arr)) {
        const char *k; dbus_uint32_t v;
        dbus_message_iter_recurse(&arr, &ent);
        dbus_message_iter_get_basic(&ent, &k);
        if (strcmp(k, want)) continue;
        dbus_message_iter_next(&ent);
        dbus_message_iter_recurse(&ent, &var);
        if (dbus_message_iter_get_arg_type(&var) != DBUS_TYPE_UINT32) return -1;
        dbus_message_iter_get_basic(&var, &v);
        return v;
    }
    return -1;
}

/* Users a{u(uuuu)} row for uid: connections, rules, bytes, sum of conn peak bytes */
static int users_row(sdbus_msg *m, dbus_uint32_t uid, dbus_uint32_t row[4]) {
    DBusMessageIter it, arr, ent, var, users, ue, st;
    dbus_message_iter_init(m->msg, &it);
    dbus_message_iter_recurse(&it, &arr);
    for (; dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_DICT_ENTRY; dbus_message_iter_next(&arr)) {
        const char *k;
        dbus_message_iter_recurse(&arr, &ent);
        dbus_message_iter_get_basic(&ent, &k);
        if (strcmp(k, "Users")) continue;
        dbus_message_iter_next(&ent);
        dbus_message_iter_recurse(&ent, &var);
        assert(!strcmp(dbus_message_iter_get_signature(&var), "a{u(uuuu)}"));
        dbus_message_iter_recurse(&var, &users);
        for (; dbus_message_iter_get_arg_type(&users) == DBUS_TYPE_DICT_ENTRY; dbus_message_iter_next(&users)) {
            dbus_uint32_t u;
            dbus_message_iter_recurse(&users, &ue);
            dbus_message_iter_get_basic(&ue, &u);
            if (u != uid) continue;
            dbus_message_iter_next(&ue);
            dbus_message_iter_recurse(&ue, &st);
            for (int i = 0; i < 4; i++) { dbus_message_iter_get_basic(&st, &row[i]); dbus_message_iter_next(&st); }
            return 1;
        }
    }
    return 0;
}

static DBusMessage *mkcall(const char *member) {
    return dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                        SDBUS_DRIVER_NAME, member);
}

static int strv_has(sdbus_msg *m, const char *want) {
    DBusMessageIter it, arr;
    if (!dbus_message_iter_init(m->msg, &it)) return 0;
    if (dbus_message_iter_get_arg_type(&it) != DBUS_TYPE_ARRAY) return 0;
    dbus_message_iter_recurse(&it, &arr);
    while (dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_STRING) {
        const char *s; dbus_message_iter_get_basic(&arr, &s);
        if (!strcmp(s, want)) return 1;
        dbus_message_iter_next(&arr);
    }
    return 0;
}

/* AddMatch/RemoveMatch rule on c; NULL on success, else the error name (static) */
static const char *match_call(sdbus_conn *c, sdbus_names *names, const char *member, const char *rule) {
    static char err[128];
    DBusMessage *m = mkcall(member);
    dbus_message_append_args(m, DBUS_TYPE_STRING, &rule, DBUS_TYPE_INVALID);
    sdbus_conn *all[] = { c };
    sdbus_msg r = do_call_in(c, names, all, 1, m);
    const char *res = NULL;
    if (dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR) {
        snprintf(err, sizeof err, "%s", dbus_message_get_error_name(r.msg));
        res = err;
    }
    sdbus_msg_free(&r); dbus_message_unref(m);
    return res;
}

static sdbus_conn *quota_conn(uid_t uid, int id) {
    sdbus_conn *c = calloc(1, sizeof *c);
    c->uid = uid; c->id = id;
    return c;
}

/* a distinct 1024-byte rule per (conn, n), so each is retained at full cost */
static const char *big_rule(int id, int n) {
    static char b[SDBUS_MAX_MATCH_RULE_LEN + 1];
    int pl = snprintf(b, sizeof b, "type='signal',member='M%d_%d", id, n);
    memset(b + pl, 'x', SDBUS_MAX_MATCH_RULE_LEN - pl - 1);
    strcpy(b + SDBUS_MAX_MATCH_RULE_LEN - 1, "'");
    return b;
}

/* AddMatch big rules on c until refused or full; returns rules stored */
static int fill(sdbus_conn *c, sdbus_names *names, const char **why) {
    int n = 0;
    *why = NULL;
    while (n < SDBUS_MAX_MATCH_RULES && !(*why = match_call(c, names, "AddMatch", big_rule(c->id, n)))) n++;
    return n;
}

static void free_conn(sdbus_conn *c) { sdbus_conn_free_fields(c); free(c); }

static void test_match_quota(sdbus_names *names) {
    const size_t cost = sdbus_match_rule_cost(SDBUS_MAX_MATCH_RULE_LEN);
    const size_t UID = SDBUS_MAX_MATCH_BYTES_PER_UID, TOT = SDBUS_MAX_MATCH_BYTES_TOTAL;
    const char *why;
    assert(sdbus__mq.total == 0 && sdbus__mq.n == 0);

    /* one uid across many connections stops at the per-uid ceiling: extra conns
       don't buy more, and the refusal is LimitsExceeded, not a disconnect */
    enum { MAXC = 64 };
    sdbus_conn *a[MAXC]; int na = 0;
    why = NULL;
    while (!why) {
        assert(na < MAXC);
        a[na] = quota_conn(1000, 100 + na);
        fill(a[na], names, &why);
        na++;
    }
    assert(!strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
    size_t held = sdbus_mquota_uid_bytes(1000);
    assert(held <= UID && held + cost > UID);
    assert(sdbus__mq.total == held);
    size_t sum = 0;
    for (int i = 0; i < na; i++) { sum += sdbus_conn_match_bytes(a[i]); assert(a[i]->match_charged == sdbus_conn_match_bytes(a[i])); }
    assert(sum == held);
    /* a refused add left the caller's set and the accounting unchanged */
    sdbus_conn *last = a[na - 1];
    int before = last->matches ? last->matches->n : 0;
    assert(match_call(last, names, "AddMatch", big_rule(last->id, 9999)));
    assert((last->matches ? last->matches->n : 0) == before && sdbus_mquota_uid_bytes(1000) == held);
    /* a brand-new connection of the same uid is refused too */
    sdbus_conn *fresh = quota_conn(1000, 99);
    why = match_call(fresh, names, "AddMatch", big_rule(99, 0));
    assert(why && !strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
    assert(sdbus_conn_match_bytes(fresh) == 0);
    /* a short rule still fits if there's room for it, a long one doesn't */
    size_t small = sdbus_match_rule_cost(strlen("type='signal'"));
    assert((held + small <= UID) == (match_call(fresh, names, "AddMatch", "type='signal'") == NULL));
    if (sdbus_conn_match_bytes(fresh)) assert(!match_call(fresh, names, "RemoveMatch", "type='signal'"));
    assert(sdbus_mquota_uid_bytes(1000) == held);
    /* root is exempt and not counted; another uid has its own allowance */
    sdbus_conn *root = quota_conn(0, 98), *other = quota_conn(1001, 97);
    assert(!match_call(root, names, "AddMatch", big_rule(98, 0)));
    assert(!match_call(other, names, "AddMatch", big_rule(97, 0)));
    assert(sdbus__mq.total == held + cost && sdbus_mquota_uid_bytes(0) == 0);

    /* RemoveMatch gives the bytes back, and the room is usable again */
    assert(!match_call(a[0], names, "RemoveMatch", big_rule(a[0]->id, 0)));
    assert(sdbus_mquota_uid_bytes(1000) == held - cost);
    assert(!match_call(fresh, names, "AddMatch", big_rule(99, 0)));
    assert(sdbus_mquota_uid_bytes(1000) == held);
    assert(!match_call(fresh, names, "RemoveMatch", big_rule(99, 0)));
    /* an unknown rule's RemoveMatch changes nothing */
    assert(match_call(fresh, names, "RemoveMatch", big_rule(99, 1)));
    assert(sdbus_mquota_uid_bytes(1000) == held - cost);

    /* duplicates are stored and charged per copy, removed one at a time */
    size_t b0 = sdbus_mquota_uid_bytes(1001);
    assert(!match_call(other, names, "AddMatch", "type='signal',member='Dup'"));
    assert(!match_call(other, names, "AddMatch", "type='signal',member='Dup'"));
    size_t dc = sdbus_match_rule_cost(strlen("type='signal',member='Dup'"));
    assert(sdbus_mquota_uid_bytes(1001) == b0 + 2 * dc);
    assert(!match_call(other, names, "RemoveMatch", "type='signal',member='Dup'"));
    assert(sdbus_mquota_uid_bytes(1001) == b0 + dc);

    /* a disconnect refunds everything the conn held */
    for (int i = 0; i < na; i++) free_conn(a[i]);
    free_conn(fresh);
    assert(sdbus_mquota_uid_bytes(1000) == 0);
    free_conn(other); free_conn(root);
    assert(sdbus__mq.total == 0 && sdbus__mq.n == 0);

    /* broker-wide: uids each under their own ceiling still stop at the total */
    enum { MAXB = 256 };
    sdbus_conn *b[MAXB]; int nb = 0;
    /* fill uid after uid; a refusal while the total still has room is that uid's
       own ceiling, so move on to the next uid */
    for (uid_t uid = 2000; ; uid++) {
        for (;;) {
            assert(nb < MAXB);
            b[nb] = quota_conn(uid, 1000 + nb);
            fill(b[nb], names, &why);
            nb++;
            if (!why) continue;
            assert(!strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
            break;
        }
        if (sdbus__mq.total + cost > TOT) break;
        assert(sdbus_mquota_uid_bytes(uid) + cost > UID);
    }
    assert(sdbus__mq.total <= TOT && sdbus__mq.total + cost > TOT);
    /* a uid holding nothing is refused: the total, not its own ceiling */
    sdbus_conn *late = quota_conn(4000, 4000);
    why = match_call(late, names, "AddMatch", big_rule(4000, 0));
    assert(why && !strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED) && sdbus_mquota_uid_bytes(4000) == 0);
    /* a malformed rule is still reported as one, not as over quota */
    why = match_call(late, names, "AddMatch", "type=signal");
    assert(why && !strcmp(why, DBUS_ERROR_MATCH_RULE_INVALID));
    free_conn(late);
    /* system accounts stay out of the shared total: polkitd-style uids still add
       while it's full, up to their own per-uid ceiling */
    size_t tot0 = sdbus__mq.total;
    sdbus_conn *sys = quota_conn(990, 990);
    assert(!match_call(sys, names, "AddMatch", big_rule(990, 0)));
    assert(sdbus_mquota_uid_bytes(990) == cost && sdbus__mq.total == tot0);
    free_conn(sys);
    assert(sdbus_mquota_uid_bytes(990) == 0 && sdbus__mq.total == tot0);

    /* the check can't wrap, even when already past a ceiling (a restored set) */
    sdbus_conn *probe = quota_conn(3000, 5000);
    assert(sdbus_mquota_refuses(probe, (size_t)-1));
    for (int i = 0; i < nb; i++) free_conn(b[i]);
    assert(sdbus__mq.total == 0);
    sdbus_matchset *rest = sdbus_match_new();
    while (rest->bytes <= UID) assert(sdbus__match_append(rest, big_rule(5000, rest->n), 0) == 0);
    probe->matches = rest;
    sdbus_mquota_sync(probe);                    /* restore: charged, never refused */
    assert(sdbus_mquota_uid_bytes(3000) > UID);
    assert(sdbus_mquota_refuses(probe, 1));
    why = match_call(probe, names, "AddMatch", "type='signal'");
    assert(why && !strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
    assert(!match_call(probe, names, "RemoveMatch", big_rule(5000, 0)));   /* shrinking still works */
    free_conn(probe);
    assert(sdbus__mq.total == 0 && sdbus__mq.n == 0);

    /* subordinate uids charged to their owner share the owner's one allowance:
       a container's many uids buy no more than the user's own conns did */
    enum { MAXS = 64 };
    sdbus_conn *s[MAXS]; int ns = 0;
    why = NULL;
    while (!why) {
        assert(ns < MAXS);
        s[ns] = quota_conn(100000 + ns, 6000 + ns);
        s[ns]->principal = 1000; s[ns]->principal_set = 1;
        fill(s[ns], names, &why);
        ns++;
    }
    assert(!strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
    held = sdbus_mquota_uid_bytes(1000);
    assert(held <= UID && held + cost > UID && sdbus__mq.total == held);
    assert(sdbus_mquota_uid_bytes(100000) == 0);
    sdbus_conn *owner = quota_conn(1000, 6999);
    why = match_call(owner, names, "AddMatch", big_rule(6999, 0));
    assert(why && !strcmp(why, DBUS_ERROR_LIMITS_EXCEEDED));
    /* a subordinate uid of a system-account owner is still in the shared total:
       either identity being unprivileged puts it there */
    sdbus_conn *sysub = quota_conn(300000, 7000);
    sysub->principal = 990; sysub->principal_set = 1;
    assert(!match_call(sysub, names, "AddMatch", big_rule(7000, 0)));
    assert(sdbus_mquota_uid_bytes(990) == cost && sdbus__mq.total == held + cost);
    /* and the reverse: a range reaching below SYS_UID_END owned by an
       unprivileged user stays in the shared total */
    sdbus_conn *lowsub = quota_conn(900, 7004);
    lowsub->principal = 1001; lowsub->principal_set = 1;
    assert(!match_call(lowsub, names, "AddMatch", big_rule(7004, 0)));
    assert(sdbus_mquota_uid_bytes(1001) == cost && sdbus__mq.total == held + 2 * cost);
    /* ambiguous uids all share one principal */
    sdbus_conn *amb1 = quota_conn(400000, 7001), *amb2 = quota_conn(400001, 7002);
    amb1->principal = amb2->principal = SDBUS_PRINCIPAL_AMBIGUOUS;
    amb1->principal_set = amb2->principal_set = 1;
    assert(!match_call(amb1, names, "AddMatch", big_rule(7001, 0)));
    assert(!match_call(amb2, names, "AddMatch", big_rule(7002, 0)));
    assert(sdbus_mquota_uid_bytes(SDBUS_PRINCIPAL_AMBIGUOUS) == 2 * cost);
    /* root stays exempt by its authenticated uid, whatever it's pinned to */
    sdbus_conn *r2 = quota_conn(0, 7003);
    r2->principal = 1000; r2->principal_set = 1;
    assert(!match_call(r2, names, "AddMatch", big_rule(7003, 0)));
    assert(sdbus_mquota_uid_bytes(1000) == held);
    for (int i = 0; i < ns; i++) free_conn(s[i]);
    free_conn(owner); free_conn(sysub); free_conn(lowsub); free_conn(amb1); free_conn(amb2); free_conn(r2);
    assert(sdbus__mq.total == 0 && sdbus__mq.n == 0);
}

int main(void) {
    sdbus_names *names = sdbus_names_new();
    test_match_quota(names);
    sdbus_conn c; memset(&c, 0, sizeof c); c.id = 1;

    /* Hello -> unique name, said_hello set */
    DBusMessage *hello = mkcall("Hello");
    sdbus_msg r = do_call(&c, names, hello);
    assert(c.said_hello == 1);
    assert(c.unique && !strcmp(c.unique, ":1.1"));
    const char *u = NULL; DBusError e; dbus_error_init(&e);
    assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_STRING, &u, DBUS_TYPE_INVALID));
    assert(!strcmp(u, ":1.1"));
    sdbus_msg_free(&r); dbus_message_unref(hello);

    /* RequestName(org.x, DO_NOT_QUEUE) on a free name -> PRIMARY_OWNER + transition */
    DBusMessage *rn = mkcall("RequestName");
    const char *nm = "org.x"; dbus_uint32_t flags = SDBUS_REQ_DO_NOT_QUEUE;
    dbus_message_append_args(rn, DBUS_TYPE_STRING, &nm, DBUS_TYPE_UINT32, &flags, DBUS_TYPE_INVALID);
    r = do_call(&c, names, rn);
    dbus_uint32_t code = 0;
    assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_UINT32, &code, DBUS_TYPE_INVALID));
    assert(code == SDBUS_REQ_PRIMARY_OWNER);
    assert(g_ntrans == 1 && g_trans[0].old_owner == -1 && g_trans[0].new_owner == 1);
    sdbus_msg_free(&r); dbus_message_unref(rn);

    /* GetNameOwner(org.x) -> our unique */
    DBusMessage *gno = mkcall("GetNameOwner");
    dbus_message_append_args(gno, DBUS_TYPE_STRING, &nm, DBUS_TYPE_INVALID);
    r = do_call(&c, names, gno);
    const char *owner = NULL;
    assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_STRING, &owner, DBUS_TYPE_INVALID));
    assert(!strcmp(owner, ":1.1"));
    sdbus_msg_free(&r); dbus_message_unref(gno);

    /* NameHasOwner(org.missing) -> false */
    DBusMessage *nho = mkcall("NameHasOwner");
    const char *miss = "org.missing";
    dbus_message_append_args(nho, DBUS_TYPE_STRING, &miss, DBUS_TYPE_INVALID);
    r = do_call(&c, names, nho);
    dbus_bool_t has = TRUE;
    assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_BOOLEAN, &has, DBUS_TYPE_INVALID));
    assert(has == FALSE);
    sdbus_msg_free(&r); dbus_message_unref(nho);

    /* ListNames includes the driver and org.x */
    DBusMessage *ln = mkcall("ListNames");
    r = do_call(&c, names, ln);
    assert(strv_has(&r, SDBUS_DRIVER_NAME));
    assert(strv_has(&r, "org.x"));
    assert(strv_has(&r, ":1.1"));
    sdbus_msg_free(&r); dbus_message_unref(ln);

    /* AddMatch installs a rule and returns empty */
    DBusMessage *am = mkcall("AddMatch");
    const char *rule = "type='signal',interface='org.freedesktop.DBus'";
    dbus_message_append_args(am, DBUS_TYPE_STRING, &rule, DBUS_TYPE_INVALID);
    r = do_call(&c, names, am);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_METHOD_RETURN);
    assert(c.matches && sdbus_match_signal(c.matches, "org.freedesktop.DBus", "X", "/p", "s", NULL, 0, NULL) == 1);
    sdbus_msg_free(&r); dbus_message_unref(am);

    /* a rule over 1024 bytes (dbus-daemon's DBUS_MAXIMUM_MATCH_RULE_LENGTH) is
       refused with LimitsExceeded and not stored; exactly 1024 is accepted */
    {
        char big[SDBUS_MAX_MATCH_RULE_LEN + 2];
        const char *pre = "type='signal',member='";
        size_t pl = strlen(pre);
        memcpy(big, pre, pl);
        memset(big + pl, 'M', SDBUS_MAX_MATCH_RULE_LEN - pl - 1);
        strcpy(big + SDBUS_MAX_MATCH_RULE_LEN - 1, "'");
        assert(strlen(big) == SDBUS_MAX_MATCH_RULE_LEN);
        int before = c.matches->n;
        const char *bp = big;
        DBusMessage *ok = mkcall("AddMatch");
        dbus_message_append_args(ok, DBUS_TYPE_STRING, &bp, DBUS_TYPE_INVALID);
        r = do_call(&c, names, ok);
        assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_METHOD_RETURN);
        assert(c.matches->n == before + 1);
        sdbus_msg_free(&r); dbus_message_unref(ok);

        memset(big + pl, 'M', SDBUS_MAX_MATCH_RULE_LEN - pl);
        strcpy(big + SDBUS_MAX_MATCH_RULE_LEN, "'");
        assert(strlen(big) == SDBUS_MAX_MATCH_RULE_LEN + 1);
        DBusMessage *lg = mkcall("AddMatch");
        dbus_message_append_args(lg, DBUS_TYPE_STRING, &bp, DBUS_TYPE_INVALID);
        r = do_call(&c, names, lg);
        assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_LIMITS_EXCEEDED));
        assert(c.matches->n == before + 1);
        sdbus_msg_free(&r); dbus_message_unref(lg);
    }

    /* AddMatch past the per-connection ceiling is refused with LimitsExceeded,
       so one client cannot pin unbounded rule memory in the broker */
    while (c.matches->n < SDBUS_MAX_MATCH_RULES)
        assert(sdbus_match_add(c.matches, "type='signal'") == 0);
    DBusMessage *amx = mkcall("AddMatch");
    const char *rule2 = "type='signal',member='Over'";
    dbus_message_append_args(amx, DBUS_TYPE_STRING, &rule2, DBUS_TYPE_INVALID);
    r = do_call(&c, names, amx);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR);
    assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_LIMITS_EXCEEDED));
    assert(c.matches->n == SDBUS_MAX_MATCH_RULES);   /* the over-limit rule was not stored */
    sdbus_msg_free(&r); dbus_message_unref(amx);

    /* GetConnectionCredentials(:1.1) -> a{sv} carrying UnixUserID, ProcessID,
       UnixGroupIDs (the 60x-dominant credentials method on the live bus) */
    c.uid = 1000; c.pid = 4242;
    c.gids[0] = 1000; c.gids[1] = 10; c.n_gids = 2;
    DBusMessage *gcc = mkcall("GetConnectionCredentials");
    const char *self = ":1.1";
    dbus_message_append_args(gcc, DBUS_TYPE_STRING, &self, DBUS_TYPE_INVALID);
    r = do_call(&c, names, gcc);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_METHOD_RETURN);
    {
        DBusMessageIter it, arr;
        assert(dbus_message_iter_init(r.msg, &it));
        assert(dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_ARRAY);
        int saw_uid = 0, saw_pid = 0, saw_gids = 0;
        dbus_uint32_t uid = 0, pid = 0; int ngids = 0;
        dbus_message_iter_recurse(&it, &arr);
        while (dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_DICT_ENTRY) {
            DBusMessageIter ent, var;
            dbus_message_iter_recurse(&arr, &ent);
            const char *key = NULL;
            dbus_message_iter_get_basic(&ent, &key);
            dbus_message_iter_next(&ent);
            dbus_message_iter_recurse(&ent, &var);
            if (!strcmp(key, "UnixUserID")) { dbus_message_iter_get_basic(&var, &uid); saw_uid = 1; }
            else if (!strcmp(key, "ProcessID")) { dbus_message_iter_get_basic(&var, &pid); saw_pid = 1; }
            else if (!strcmp(key, "UnixGroupIDs")) {
                DBusMessageIter au; dbus_message_iter_recurse(&var, &au);
                while (dbus_message_iter_get_arg_type(&au) == DBUS_TYPE_UINT32) {
                    ngids++; dbus_message_iter_next(&au);
                }
                saw_gids = 1;
            }
            dbus_message_iter_next(&arr);
        }
        assert(saw_uid && uid == 1000);
        assert(saw_pid && pid == 4242);
        assert(saw_gids && ngids == 2);
    }
    sdbus_msg_free(&r); dbus_message_unref(gcc);

    /* GetConnectionCredentials for an unowned name -> NameHasNoOwner */
    DBusMessage *gccn = mkcall("GetConnectionCredentials");
    dbus_message_append_args(gccn, DBUS_TYPE_STRING, &miss, DBUS_TYPE_INVALID);
    r = do_call(&c, names, gccn);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR);
    assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_NAME_HAS_NO_OWNER));
    sdbus_msg_free(&r); dbus_message_unref(gccn);

    /* Introspect -> XML naming the driver interface */
    DBusMessage *intro = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                                      "org.freedesktop.DBus.Introspectable", "Introspect");
    r = do_call(&c, names, intro);
    const char *xml = NULL;
    assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_STRING, &xml, DBUS_TYPE_INVALID));
    assert(strstr(xml, "<interface name=\"org.freedesktop.DBus\">"));
    assert(strstr(xml, "ListQueuedOwners"));
    sdbus_msg_free(&r); dbus_message_unref(intro);

    /* Properties: Get Features -> variant(as), GetAll -> 2 entries,
       Set -> PropertyReadOnly, unknown -> UnknownProperty */
    const char *dif = SDBUS_DRIVER_NAME, *feat = "Features", *bogusp = "Nope";
    DBusMessage *pg = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                                   "org.freedesktop.DBus.Properties", "Get");
    dbus_message_append_args(pg, DBUS_TYPE_STRING, &dif, DBUS_TYPE_STRING, &feat, DBUS_TYPE_INVALID);
    r = do_call(&c, names, pg);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_METHOD_RETURN);
    assert(!strcmp(dbus_message_get_signature(r.msg), "v"));
    sdbus_msg_free(&r); dbus_message_unref(pg);

    DBusMessage *pa = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                                   "org.freedesktop.DBus.Properties", "GetAll");
    dbus_message_append_args(pa, DBUS_TYPE_STRING, &dif, DBUS_TYPE_INVALID);
    r = do_call(&c, names, pa);
    assert(!strcmp(dbus_message_get_signature(r.msg), "a{sv}"));
    { DBusMessageIter it, arr; int n = 0;
      dbus_message_iter_init(r.msg, &it); dbus_message_iter_recurse(&it, &arr);
      while (dbus_message_iter_get_arg_type(&arr) == DBUS_TYPE_DICT_ENTRY) { n++; dbus_message_iter_next(&arr); }
      assert(n == 2); }
    sdbus_msg_free(&r); dbus_message_unref(pa);

    DBusMessage *pu = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                                   "org.freedesktop.DBus.Properties", "Get");
    dbus_message_append_args(pu, DBUS_TYPE_STRING, &dif, DBUS_TYPE_STRING, &bogusp, DBUS_TYPE_INVALID);
    r = do_call(&c, names, pu);
    assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_UNKNOWN_PROPERTY));
    sdbus_msg_free(&r); dbus_message_unref(pu);

    DBusMessage *ps = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                                   "org.freedesktop.DBus.Properties", "Set");
    dbus_message_append_args(ps, DBUS_TYPE_STRING, &dif, DBUS_TYPE_STRING, &feat, DBUS_TYPE_INVALID);
    r = do_call(&c, names, ps);
    assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_PROPERTY_READ_ONLY));
    sdbus_msg_free(&r); dbus_message_unref(ps);

    /* ListQueuedOwners: primary owner first, then the queue */
    { sdbus_transition t[1]; int nt = 0;
      assert(sdbus_names_request(names, c.id, "org.q", 0, t, &nt) == SDBUS_REQ_PRIMARY_OWNER);
      sdbus_names_alloc_unique(names, 2);
      assert(sdbus_names_request(names, 2, "org.q", 0, t, &nt) == SDBUS_REQ_IN_QUEUE); }
    const char *qn = "org.q";
    DBusMessage *lq = mkcall("ListQueuedOwners");
    dbus_message_append_args(lq, DBUS_TYPE_STRING, &qn, DBUS_TYPE_INVALID);
    r = do_call(&c, names, lq);
    { char **v = NULL; int n = 0;
      assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_ARRAY, DBUS_TYPE_STRING, &v, &n, DBUS_TYPE_INVALID));
      assert(n == 2 && !strcmp(v[0], ":1.1") && !strcmp(v[1], ":1.2"));
      dbus_free_string_array(v); }
    sdbus_msg_free(&r); dbus_message_unref(lq);

    const char *nobody = "org.nobody";
    DBusMessage *lqn = mkcall("ListQueuedOwners");
    dbus_message_append_args(lqn, DBUS_TYPE_STRING, &nobody, DBUS_TYPE_INVALID);
    r = do_call(&c, names, lqn);
    assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_NAME_HAS_NO_OWNER));
    sdbus_msg_free(&r); dbus_message_unref(lqn);

    /* RequestName honors own policy: denied name -> AccessDenied, allowed -> owner */
    {
        sdbus_policy *pol = sdbus_policy_parse("context = default\ndeny = own:*\nallow = own:org.ok\n");
        g_pol = pol;
        const char *deny = "org.secret", *ok = "org.ok"; dbus_uint32_t fl = 0;
        DBusMessage *rd = mkcall("RequestName");
        dbus_message_append_args(rd, DBUS_TYPE_STRING, &deny, DBUS_TYPE_UINT32, &fl, DBUS_TYPE_INVALID);
        r = do_call(&c, names, rd);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_ACCESS_DENIED));
        assert(sdbus_names_owner(names, "org.secret") < 0);
        sdbus_msg_free(&r); dbus_message_unref(rd);
        DBusMessage *ro = mkcall("RequestName");
        dbus_message_append_args(ro, DBUS_TYPE_STRING, &ok, DBUS_TYPE_UINT32, &fl, DBUS_TYPE_INVALID);
        r = do_call(&c, names, ro);
        dbus_uint32_t rc = 0;
        assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_UINT32, &rc, DBUS_TYPE_INVALID));
        assert(rc == SDBUS_REQ_PRIMARY_OWNER);
        sdbus_msg_free(&r); dbus_message_unref(ro);
        const char *uq = ":1.99";
        DBusMessage *ru = mkcall("RequestName");
        dbus_message_append_args(ru, DBUS_TYPE_STRING, &uq, DBUS_TYPE_UINT32, &fl, DBUS_TYPE_INVALID);
        r = do_call(&c, names, ru);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_INVALID_ARGS));
        sdbus_msg_free(&r); dbus_message_unref(ru);
        g_pol = NULL;
        sdbus_policy_free(pol);
    }

    /* ListActivatableNames: driver name + every service-table entry */
    sdbus_svc_ent ents[2] = { { .name = "org.act.one" }, { .name = "org.act.two" } };
    sdbus_svctab tab = { ents, 2 };
    g_tab = &tab;
    DBusMessage *lan = mkcall("ListActivatableNames");
    r = do_call(&c, names, lan);
    assert(strv_has(&r, SDBUS_DRIVER_NAME) && strv_has(&r, "org.act.one") && strv_has(&r, "org.act.two"));
    sdbus_msg_free(&r); dbus_message_unref(lan);
    g_tab = NULL;

    /* Ping -> empty return */
    DBusMessage *ping = mkcall("Ping");
    r = do_call(&c, names, ping);
    assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_METHOD_RETURN);
    sdbus_msg_free(&r); dbus_message_unref(ping);

    /* per-conn name cap: fill the registry to the ceiling for conn 1 (cheaply,
       via the names API), then a driver RequestName for a NEW name is rejected
       with LimitsExceeded, while re-requesting an already-held name still works. */
    {
        sdbus_transition tt[1]; int ntt = 0;
        for (int i = 0; i < SDBUS_MAX_NAMES_PER_CONN; i++) {
            char nm[32]; sprintf(nm, "org.cap.n%d", i);
            sdbus_names_request(names, c.id, nm, 0, tt, &ntt);
        }
        DBusMessage *over = mkcall("RequestName");
        const char *newnm = "org.cap.overflow"; dbus_uint32_t f = SDBUS_REQ_DO_NOT_QUEUE;
        dbus_message_append_args(over, DBUS_TYPE_STRING, &newnm, DBUS_TYPE_UINT32, &f, DBUS_TYPE_INVALID);
        r = do_call(&c, names, over);
        assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_LIMITS_EXCEEDED));
        sdbus_msg_free(&r); dbus_message_unref(over);

        /* re-requesting a name already held bypasses the cap -> ALREADY_OWNER */
        DBusMessage *re = mkcall("RequestName");
        const char *held = "org.cap.n0"; dbus_uint32_t f2 = 0;
        dbus_message_append_args(re, DBUS_TYPE_STRING, &held, DBUS_TYPE_UINT32, &f2, DBUS_TYPE_INVALID);
        r = do_call(&c, names, re);
        dbus_uint32_t rc = 0;
        assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_UINT32, &rc, DBUS_TYPE_INVALID));
        assert(rc == SDBUS_REQ_ALREADY_OWNER);
        sdbus_msg_free(&r); dbus_message_unref(re);
    }

    {   /* Debug.Stats: match rules and the bytes they retain, per connection and per
           user, for sizing the per-uid and broker-wide caps from real workloads */
        sdbus_conn d, f; memset(&d, 0, sizeof d); memset(&f, 0, sizeof f);
        d.id = 2; d.uid = 4001; d.unique = ":1.2"; d.matches = sdbus_match_new();
        /* f is a subordinate uid of 4001: Users groups by accounting principal */
        f.id = 3; f.uid = 204001; f.principal = 4001; f.principal_set = 1;
        f.unique = ":1.3"; f.matches = sdbus_match_new();
        f.mon_matches = sdbus_match_new();
        const char *ra = "type='signal',member='A'", *rb = "type='signal',interface='x.Y'";
        size_t ca = sdbus_match_rule_cost(strlen(ra)), cb = sdbus_match_rule_cost(strlen(rb));
        assert(sdbus_match_add(d.matches, ra) == 0 && sdbus_match_add(d.matches, rb) == 0);
        assert(sdbus_match_remove(d.matches, rb) == 0);        /* d: 1 rule now, peak 2 */
        assert(sdbus_match_add(f.matches, ra) == 0);
        assert(sdbus_match_add(f.mon_matches, rb) == 0);       /* monitor rules count too */
        d.authed = f.authed = 1; c.authed = 1;
        sdbus_conn pre; memset(&pre, 0, sizeof pre);   /* pre-auth: no creds yet */
        pre.id = 4; pre.uid = (uid_t)-1;
        assert(getuid() != 4001);
        c.uid = getuid();
        sdbus_conn *all3[] = { &d, &c, &pre, &f };   /* 4001 split: grouping must not rely on order */

        DBusMessage *gcs = mkstats("GetConnectionStats");
        const char *dn = ":1.2";
        dbus_message_append_args(gcs, DBUS_TYPE_STRING, &dn, DBUS_TYPE_INVALID);
        r = do_call_in(&c, names, all3, 4, gcs);
        assert(dict_u32(&r, "MatchRules") == 1);
        assert(dict_u32(&r, "MatchBytes") == (long)ca);
        assert(dict_u32(&r, "PeakMatchRules") == 2);
        assert(dict_u32(&r, "PeakMatchBytes") == (long)(ca + cb));
        assert(dict_u32(&r, "UnixUserID") == 4001);
        sdbus_msg_free(&r); dbus_message_unref(gcs);

        gcs = mkstats("GetConnectionStats");
        const char *fn = ":1.3";
        dbus_message_append_args(gcs, DBUS_TYPE_STRING, &fn, DBUS_TYPE_INVALID);
        r = do_call_in(&c, names, all3, 4, gcs);
        assert(dict_u32(&r, "MatchRules") == 2 && dict_u32(&r, "MatchBytes") == (long)(ca + cb));
        assert(dict_u32(&r, "UnixUserID") == 204001);      /* the conn's own uid */
        sdbus_msg_free(&r); dbus_message_unref(gcs);

        dbus_uint32_t row[4];
        DBusMessage *gs = mkstats("GetStats");
        r = do_call_in(&c, names, all3, 4, gs);
        assert(dict_u32(&r, "ActiveConnections") == 3);
        assert(dict_u32(&r, "IncompleteConnections") == 1);
        assert(!users_row(&r, (dbus_uint32_t)-1, row));
        assert(dict_u32(&r, "MatchRules") == (long)(c.matches->n + 3));
        assert(dict_u32(&r, "MatchBytes") == (long)(c.matches->bytes + 2 * ca + cb));
        assert(users_row(&r, 4001, row));
        assert(row[0] == 2 && row[1] == 3 && row[2] == 2 * ca + cb && row[3] == (ca + cb) + (ca + cb));
        assert(!users_row(&r, 204001, row));
        assert(users_row(&r, getuid(), row) && row[0] == 1 && row[2] == c.matches->bytes);
        sdbus_msg_free(&r); dbus_message_unref(gs);

        /* another user's caller may not read the bus's rule inventory */
        gs = mkstats("GetStats");
        r = do_call_in(&f, names, all3, 4, gs);
        assert(dbus_message_get_type(r.msg) == DBUS_MESSAGE_TYPE_ERROR);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_ACCESS_DENIED));
        sdbus_msg_free(&r); dbus_message_unref(gs);
        gcs = mkstats("GetConnectionStats");
        dbus_message_append_args(gcs, DBUS_TYPE_STRING, &dn, DBUS_TYPE_INVALID);
        r = do_call_in(&f, names, all3, 4, gcs);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_ACCESS_DENIED));
        sdbus_msg_free(&r); dbus_message_unref(gcs);

        gcs = mkstats("GetConnectionStats");
        const char *gone = ":1.99";
        dbus_message_append_args(gcs, DBUS_TYPE_STRING, &gone, DBUS_TYPE_INVALID);
        r = do_call_in(&c, names, all3, 4, gcs);
        assert(!strcmp(dbus_message_get_error_name(r.msg), DBUS_ERROR_NAME_HAS_NO_OWNER));
        sdbus_msg_free(&r); dbus_message_unref(gcs);

        /* no interface field: found by member, as dbus-daemon does */
        gs = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH, NULL, "GetStats");
        r = do_call_in(&c, names, all3, 4, gs);
        assert(dict_u32(&r, "ActiveConnections") == 3);
        sdbus_msg_free(&r); dbus_message_unref(gs);

        /* a named foreign interface does not reach it */
        DBusMessage *wi = mkcall("GetStats");
        dbus_message_set_sender(wi, c.unique); dbus_message_set_serial(wi, 102);
        sdbus_msg wm; memset(&wm, 0, sizeof wm); wm.msg = wi; wm.member = "GetStats";
        assert(sdbus_driver_dispatch(&wm, &c, names, all3, 4, NULL, NULL, record_broadcast, NULL) == -1);
        dbus_message_unref(wi);

        DBusMessage *in = dbus_message_new_method_call(SDBUS_DRIVER_NAME, SDBUS_DRIVER_PATH,
                                "org.freedesktop.DBus.Introspectable", "Introspect");
        r = do_call(&c, names, in);
        const char *xml = NULL;
        assert(dbus_message_get_args(r.msg, &e, DBUS_TYPE_STRING, &xml, DBUS_TYPE_INVALID));
        assert(strstr(xml, "org.freedesktop.DBus.Debug.Stats") && strstr(xml, "GetConnectionStats"));
        sdbus_msg_free(&r); dbus_message_unref(in);
        sdbus_conn_free_fields(&d); sdbus_conn_free_fields(&f);
    }

    /* unknown member -> dispatch returns -1 */
    DBusMessage *bogus = mkcall("NoSuchMethod");
    dbus_message_set_sender(bogus, c.unique);
    dbus_message_set_serial(bogus, 200);
    sdbus_msg bm; memset(&bm, 0, sizeof bm); bm.msg = bogus; bm.member = "NoSuchMethod";
    sdbus_conn *all[] = { &c };
    assert(sdbus_driver_dispatch(&bm, &c, names, all, 1, NULL, NULL, record_broadcast, NULL) == -1);
    dbus_message_unref(bogus);

    sdbus_conn_free_fields(&c);
    sdbus_names_free(names);
    printf("all sdbus_driver tests passed\n");
    return 0;
}
