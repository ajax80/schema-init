#include "../sdbus_route.h"
#include <dbus/dbus.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

/* marshal a DBusMessage and parse its header; the buffer is kept alive (wire
   strings point into it) and freed at the end. */
static unsigned char *g_bufs[64]; static int g_nbufs;
static sdbus_wire_msg wtake(DBusMessage *m, dbus_uint32_t serial) {
    dbus_message_set_serial(m, serial);
    char *raw = NULL; int len = 0;
    assert(dbus_message_marshal(m, &raw, &len));
    unsigned char *keep = malloc(len);
    memcpy(keep, raw, len); dbus_free(raw);
    g_bufs[g_nbufs++] = keep;
    sdbus_wire_msg wm;
    assert(sdbus_wire_parse(keep, len, &wm) == len);
    return wm;
}

static void test_no_policy_file_default_allows_broadcast(void) {
    sdbus_names *names = sdbus_names_new();
    sdbus_replies *replies = sdbus_replies_new();

    sdbus_conn s1 = {0}, s2 = {0};
    s1.id = 1; s1.uid = 1000; s1.gids[0] = 1000; s1.n_gids = 1;
    s2.id = 2; s2.uid = 1000; s2.gids[0] = 1000; s2.n_gids = 1;
    s2.matches = sdbus_match_new();
    sdbus_match_add(s2.matches, "type='signal',interface='org.sig'");
    sdbus_conn *all[] = { &s1, &s2 };

    sdbus_policy *pol = sdbus_policy_parse(SDBUS_NO_POLICY_FILE_DEFAULT);

    DBusMessage *sig = dbus_message_new_signal("/p", "org.sig", "Changed");
    dbus_message_set_serial(sig, 1);
    char *raw = NULL; int len = 0;
    assert(dbus_message_marshal(sig, &raw, &len));
    sdbus_wire_msg wm;
    assert(sdbus_wire_parse((unsigned char *)raw, len, &wm) == len);

    int synth, denied, tg[8];
    int n = sdbus_route_targets(&wm, &s1, names, all, 2, pol, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 2 && !denied);

    dbus_free(raw);
    dbus_message_unref(sig);
    sdbus_policy_free(pol);
    sdbus_names_free(names);
    sdbus_replies_free(replies);
    sdbus_match_free(s2.matches);
    printf("test_no_policy_file_default_allows_broadcast OK\n");
}

/* A subscriber that the recipient-side policy forbids must be dropped from a
   broadcast, while a subscriber the policy allows still gets it. */
static void test_receive_policy_filters_a_subscriber(void) {
    sdbus_names *names = sdbus_names_new();
    sdbus_replies *replies = sdbus_replies_new();
    sdbus_conn src = {0}, deny = {0}, ok = {0};
    src.id = 1; src.uid = 1000; src.gids[0] = 1000; src.n_gids = 1;
    deny.id = 2; deny.uid = 1000; deny.gids[0] = 1000; deny.n_gids = 1;
    ok.id = 3; ok.uid = 1001; ok.gids[0] = 1001; ok.n_gids = 1;
    src.unique = sdbus_names_alloc_unique(names, 1);
    deny.unique = sdbus_names_alloc_unique(names, 2);
    ok.unique = sdbus_names_alloc_unique(names, 3);
    sdbus_transition t[1]; int nt;
    sdbus_names_request(names, 1, "org.sigsrc", 0, t, &nt);   /* the sender's well-known name */
    deny.matches = sdbus_match_new(); sdbus_match_add(deny.matches, "type='signal',interface='org.sig'");
    ok.matches = sdbus_match_new();   sdbus_match_add(ok.matches,   "type='signal',interface='org.sig'");
    sdbus_conn *all[] = { &src, &deny, &ok };

    /* default allows receiving signals; uid 1000 may not receive from org.sigsrc */
    sdbus_policy *pol = sdbus_policy_parse(
        "context = default\nallow = send_type:signal\nallow = receive_type:signal\n"
        "context = user:1000\ndeny = receive_sender:org.sigsrc,receive_type:signal\n");
    assert(pol->has_recv_rule == 1);

    int tg[8], synth, denied;
    DBusMessage *sig = dbus_message_new_signal("/p", "org.sig", "Changed");
    sdbus_wire_msg sm = wtake(sig, 20);
    int n = sdbus_route_targets(&sm, &src, names, all, 3, pol, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 3);        /* uid-1000 subscriber filtered; uid-1001 delivered */
    dbus_message_unref(sig);

    sdbus_policy_free(pol);
    sdbus_match_free(deny.matches); sdbus_match_free(ok.matches);
    sdbus_names_free(names); sdbus_replies_free(replies);
    printf("test_receive_policy_filters_a_subscriber OK\n");
}

int main(void) {
    sdbus_names *names = sdbus_names_new();
    sdbus_replies *replies = sdbus_replies_new();

    sdbus_conn c1 = {0}, c2 = {0}, c3 = {0};
    c1.id = 1; c1.uid = 1000; c1.gids[0] = 1000; c1.n_gids = 1;
    c2.id = 2; c2.uid = 1000; c2.gids[0] = 1000; c2.n_gids = 1;
    c3.id = 3; c3.uid = 1000; c3.gids[0] = 1000; c3.n_gids = 1;
    c1.unique = sdbus_names_alloc_unique(names, 1);
    c2.unique = sdbus_names_alloc_unique(names, 2);
    c3.unique = sdbus_names_alloc_unique(names, 3);
    sdbus_transition t[1]; int nt;
    sdbus_names_request(names, 2, "org.svc", 0, t, &nt);
    c3.matches = sdbus_match_new();
    sdbus_match_add(c3.matches, "type='signal',interface='org.sig'");

    sdbus_conn *all[] = { &c1, &c2, &c3 };
    int tg[8], synth, denied, n;

    sdbus_policy *allow = sdbus_policy_parse(
        "context = default\nallow = send_destination:*\nallow = send_type:signal\n");

    /* 1. method_call to org.svc -> unicast to owner conn 2, records pending reply */
    DBusMessage *call = dbus_message_new_method_call("org.svc", "/p", "org.if", "M");
    sdbus_wire_msg cm = wtake(call, 5);
    n = sdbus_route_targets(&cm, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 2 && !synth && !denied);

    /* 2. the reply from conn 2 routes back to conn 1, bypassing policy */
    DBusMessage *ret = dbus_message_new_method_return(call);
    sdbus_wire_msg rm = wtake(ret, 6);
    assert(rm.has_reply_serial && rm.reply_serial == 5);
    n = sdbus_route_targets(&rm, &c2, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 1);
    sdbus_wire_msg rm2 = wtake(ret, 7);
    n = sdbus_route_targets(&rm2, &c2, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 0);                                   /* consumed */

    /* 3. method_call to an unowned name -> synth ServiceUnknown */
    DBusMessage *call2 = dbus_message_new_method_call("org.nope", "/p", "org.if", "M");
    sdbus_wire_msg cm2 = wtake(call2, 8);
    n = sdbus_route_targets(&cm2, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 0 && synth == SDBUS_ROUTE_NO_OWNER && !denied);

    /* 4. broadcast signal -> only conns whose match set accepts it (conn 3) */
    DBusMessage *sig = dbus_message_new_signal("/p", "org.sig", "Changed");
    sdbus_wire_msg sm = wtake(sig, 9);
    n = sdbus_route_targets(&sm, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 3);

    /* 5. directed signal -> unicast to the destination owner */
    DBusMessage *dsig = dbus_message_new_signal("/p", "org.sig", "Changed");
    dbus_message_set_destination(dsig, "org.svc");
    sdbus_wire_msg dsm = wtake(dsig, 10);
    n = sdbus_route_targets(&dsm, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 2);

    /* 6. policy denial sets *denied */
    sdbus_policy *narrow = sdbus_policy_parse(
        "context = default\nallow = send_destination:org.allowed\n");
    DBusMessage *call3 = dbus_message_new_method_call("org.svc", "/p", "org.if", "M");
    sdbus_wire_msg cm3 = wtake(call3, 11);
    n = sdbus_route_targets(&cm3, &c1, names, all, 3, narrow, replies, &synth, &denied, tg, 8);
    assert(n == 0 && denied == 1 && !synth);

    /* 7. a caller at its pending-reply cap: the call is not routed, synth says
       LIMITED (broker answers LimitsExceeded); a NO_REPLY_EXPECTED call still goes */
    for (uint32_t i = 0; i < SDBUS_MAX_REPLIES_PER_CONN; i++)
        assert(sdbus_replies_record(replies, 2, 1000 + i, 1, 1000) == 0);
    DBusMessage *call4 = dbus_message_new_method_call("org.svc", "/p", "org.if", "M");
    sdbus_wire_msg cm4 = wtake(call4, 12);
    int before = replies->n;
    n = sdbus_route_targets(&cm4, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 0 && synth == SDBUS_ROUTE_LIMITED && !denied && replies->n == before);
    dbus_message_set_no_reply(call4, TRUE);
    sdbus_wire_msg cm5 = wtake(call4, 13);
    n = sdbus_route_targets(&cm5, &c1, names, all, 3, allow, replies, &synth, &denied, tg, 8);
    assert(n == 1 && tg[0] == 2 && !synth);
    dbus_message_unref(call4);

    /* 8. the per-uid pending-reply cap is per accounting principal: a subordinate
       uid charged to 1000 is refused once 1000's budget is spent across other
       conns; an unrelated uid isn't, and root stays exempt */
    {
        sdbus_replies *rt = sdbus_replies_new();
        for (uint32_t i = 0; i < SDBUS_MAX_REPLIES_PER_UID; i++)
            assert(sdbus_replies_record(rt, 2, i, 100 + (int)(i / SDBUS_MAX_REPLIES_PER_CONN), 1000) == 0);
        sdbus_conn sub = c1; sub.id = 50; sub.uid = 100000; sub.principal = 1000; sub.principal_set = 1;
        sdbus_conn lone = c1; lone.id = 51; lone.uid = 100001;
        sdbus_conn root = c1; root.id = 52; root.uid = 0;
        DBusMessage *c8 = dbus_message_new_method_call("org.svc", "/p", "org.if", "M");
        sdbus_wire_msg m8 = wtake(c8, 14);
        n = sdbus_route_targets(&m8, &sub, names, all, 3, allow, rt, &synth, &denied, tg, 8);
        assert(n == 0 && synth == SDBUS_ROUTE_LIMITED);
        sdbus_wire_msg m9 = wtake(c8, 15);
        n = sdbus_route_targets(&m9, &lone, names, all, 3, allow, rt, &synth, &denied, tg, 8);
        assert(n == 1 && !synth && rt->ents[rt->n - 1].uid == 100001);
        sdbus_wire_msg m10 = wtake(c8, 16);
        root.principal = 1000; root.principal_set = 1;     /* even mis-pinned, root is exempt */
        n = sdbus_route_targets(&m10, &root, names, all, 3, allow, rt, &synth, &denied, tg, 8);
        assert(n == 1 && !synth && rt->ents[rt->n - 1].uid == 0);
        dbus_message_unref(c8);
        sdbus_replies_free(rt);
    }

    dbus_message_unref(call); dbus_message_unref(ret); dbus_message_unref(call2);
    dbus_message_unref(sig); dbus_message_unref(dsig); dbus_message_unref(call3);
    sdbus_policy_free(allow); sdbus_policy_free(narrow);
    sdbus_match_free(c3.matches);
    sdbus_names_free(names); sdbus_replies_free(replies);
    for (int i = 0; i < g_nbufs; i++) free(g_bufs[i]);

    test_no_policy_file_default_allows_broadcast();
    test_receive_policy_filters_a_subscriber();

    printf("all sdbus_route tests passed\n");
    return 0;
}
