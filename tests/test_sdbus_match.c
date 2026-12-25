#include <malloc.h>
#include "sdbus_match.h"
#include <assert.h>
#include <stdio.h>

int main(void) {
    sdbus_matchset *m = sdbus_match_new();

    /* a specific signal rule */
    assert(sdbus_match_add(m,
        "type='signal',interface='org.freedesktop.DBus',member='NameOwnerChanged'") == 0);

    /* matching signal -> 1 */
    assert(sdbus_match_signal(m, "org.freedesktop.DBus", "NameOwnerChanged",
                              "/org/freedesktop/DBus", "org.freedesktop.DBus", NULL, 0, NULL) == 1);
    /* wrong interface -> 0 */
    assert(sdbus_match_signal(m, "org.other", "NameOwnerChanged", "/p", "s", NULL, 0, NULL) == 0);
    /* wrong member -> 0 */
    assert(sdbus_match_signal(m, "org.freedesktop.DBus", "NameAcquired", "/p", "s", NULL, 0, NULL) == 0);

    /* exact-string removal stops matching */
    assert(sdbus_match_remove(m,
        "type='signal',interface='org.freedesktop.DBus',member='NameOwnerChanged'") == 0);
    assert(sdbus_match_signal(m, "org.freedesktop.DBus", "NameOwnerChanged",
                              "/org/freedesktop/DBus", "org.freedesktop.DBus", NULL, 0, NULL) == 0);
    /* removing a non-present rule -> -1 */
    assert(sdbus_match_remove(m, "type='signal'") == -1);

    /* a bare type='signal' rule matches any signal */
    assert(sdbus_match_add(m, "type='signal'") == 0);
    assert(sdbus_match_signal(m, "any.iface", "AnyMember", "/any", "any", NULL, 0, NULL) == 1);

    /* path_namespace matches under the namespace */
    sdbus_matchset *m2 = sdbus_match_new();
    assert(sdbus_match_add(m2, "type='signal',path_namespace='/org/example'") == 0);
    assert(sdbus_match_signal(m2, "i", "M", "/org/example/Foo", "s", NULL, 0, NULL) == 1);
    assert(sdbus_match_signal(m2, "i", "M", "/org/example", "s", NULL, 0, NULL) == 1);
    assert(sdbus_match_signal(m2, "i", "M", "/org/other", "s", NULL, 0, NULL) == 0);

    /* PipeWire's portal module indents its rule with tabs; dbus-daemon takes them */
    sdbus_matchset *mw = sdbus_match_new();
    assert(sdbus_match_add(mw, "type='signal',\t\t\t   sender='org.freedesktop.DBus',\t\t\t   interface='org.freedesktop.DBus',"
                               "\t\t\t   member='NameOwnerChanged',\t\t\t   arg0='org.freedesktop.portal.Desktop'") == 0);
    assert(!strcmp(mw->rules[0].member, "NameOwnerChanged"));
    assert(!strcmp(mw->rules[0].arg0, "org.freedesktop.portal.Desktop"));
    assert(sdbus_match_add(mw, "\ttype \t='signal',\r\n member='A',\t") == 0);
    assert(!strcmp(mw->rules[1].type, "signal") && !strcmp(mw->rules[1].member, "A"));
    assert(sdbus_match_add(mw, "type='signal',\vmember='A'") == -1);
    assert(sdbus_match_add(mw, "type\t") == -1);
    /* whitespace inside a key: refused, but a rule an older broker took still restores */
    assert(sdbus_match_add(mw, "foo bar='x',member='M'") == -1);
    assert(sdbus__match_append(mw, "foo bar='x',member='M'", 0) == 0 && !strcmp(mw->rules[2].member, "M"));
    sdbus_match_free(mw);

    /* malformed rules -> -1 */
    sdbus_matchset *m3 = sdbus_match_new();
    assert(sdbus_match_add(m3, "type signal") == -1);          /* no '=' */
    assert(sdbus_match_add(m3, "type=signal") == -1);          /* unquoted */
    assert(sdbus_match_add(m3, "type='signal") == -1);         /* unterminated quote */

    /* a non-signal-typed rule never matches a signal */
    sdbus_matchset *m4 = sdbus_match_new();
    assert(sdbus_match_add(m4, "type='method_call',interface='i'") == 0);
    assert(sdbus_match_signal(m4, "i", "M", "/p", "s", NULL, 0, NULL) == 0);

    /* sender= resolution: a rule naming the emitter by a WELL-KNOWN name must
       match a signal whose wire sender is the emitter's UNIQUE name, so long as
       that connection owns the well-known name. This is the automount bug: gvfs
       and Solid subscribe with sender='org.freedesktop.UDisks2', but udisksd
       emits InterfacesAdded as ":1.6". */
    sdbus_matchset *m5 = sdbus_match_new();
    assert(sdbus_match_add(m5, "type='signal',interface='org.freedesktop.DBus.ObjectManager',"
                               "member='InterfacesAdded',sender='org.freedesktop.UDisks2'") == 0);
    const char *owned[] = { "org.freedesktop.UDisks2" };
    /* emitter :1.6 owns the well-known name -> match */
    assert(sdbus_match_signal(m5, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded",
                              "/org/freedesktop/UDisks2", ":1.6", owned, 1, NULL) == 1);
    /* same unique emitter but NOT owning that name -> no match */
    assert(sdbus_match_signal(m5, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded",
                              "/org/freedesktop/UDisks2", ":1.6", NULL, 0, NULL) == 0);

    /* a rule naming the emitter by its unique name matches that unique sender,
       and rejects a different emitter that merely owns some other name */
    sdbus_matchset *m6 = sdbus_match_new();
    assert(sdbus_match_add(m6, "type='signal',sender=':1.6'") == 0);
    assert(sdbus_match_signal(m6, "i", "M", "/p", ":1.6", NULL, 0, NULL) == 1);
    assert(sdbus_match_signal(m6, "i", "M", "/p", ":1.7", owned, 1, NULL) == 0);

    /* arg0 exact: PropertiesChanged carries the interface name as arg0. A proxy
       watching one interface must not receive the other 25k interfaces' changes. */
    sdbus_matchset *m7 = sdbus_match_new();
    assert(sdbus_match_add(m7, "type='signal',interface='org.freedesktop.DBus.Properties',"
                               "member='PropertiesChanged',arg0='org.foo.Bar'") == 0);
    assert(sdbus_match_signal(m7, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                              "/p", ":1.9", NULL, 0, "org.foo.Bar") == 1);   /* right iface */
    assert(sdbus_match_signal(m7, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                              "/p", ":1.9", NULL, 0, "org.other.Iface") == 0); /* wrong iface */
    assert(sdbus_match_signal(m7, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                              "/p", ":1.9", NULL, 0, NULL) == 0);             /* no string arg0 */

    /* arg0namespace: NameOwnerChanged watch over a name subtree (g_bus_watch_name
       family). Matches the name itself and any dotted child, not a prefix collision. */
    sdbus_matchset *m8 = sdbus_match_new();
    assert(sdbus_match_add(m8, "type='signal',member='NameOwnerChanged',"
                               "arg0namespace='org.foo'") == 0);
    assert(sdbus_match_signal(m8, "i", "NameOwnerChanged", "/p", "s", NULL, 0, "org.foo") == 1);
    assert(sdbus_match_signal(m8, "i", "NameOwnerChanged", "/p", "s", NULL, 0, "org.foo.Bar") == 1);
    assert(sdbus_match_signal(m8, "i", "NameOwnerChanged", "/p", "s", NULL, 0, "org.foobar") == 0);
    assert(sdbus_match_signal(m8, "i", "NameOwnerChanged", "/p", "s", NULL, 0, "org.other") == 0);
    assert(sdbus_match_signal(m8, "i", "NameOwnerChanged", "/p", "s", NULL, 0, NULL) == 0);

    /* a rule without any arg constraint ignores arg0 entirely (over-deliver-safe) */
    sdbus_matchset *m9 = sdbus_match_new();
    assert(sdbus_match_add(m9, "type='signal',member='PropertiesChanged'") == 0);
    assert(sdbus_match_signal(m9, "i", "PropertiesChanged", "/p", "s", NULL, 0, "anything") == 1);
    assert(sdbus_match_signal(m9, "i", "PropertiesChanged", "/p", "s", NULL, 0, NULL) == 1);

    sdbus_match_free(m); sdbus_match_free(m2); sdbus_match_free(m3); sdbus_match_free(m4);
    sdbus_match_free(m5); sdbus_match_free(m6); sdbus_match_free(m7); sdbus_match_free(m8);
    sdbus_match_free(m9);
    /* monitor matching: empty set = all; type/destination/well-known sender */
    {
        assert(sdbus_match_message(NULL, "method_call", "i", "m", "/p", NULL, ":1.1", NULL, 0, ":1.2", NULL, 0));
        sdbus_matchset *mm = sdbus_match_new();
        assert(sdbus_match_message(mm, "error", NULL, NULL, NULL, NULL, ":1.1", NULL, 0, NULL, NULL, 0));
        assert(sdbus_match_add(mm, "type='method_call',destination='org.w'") == 0);
        const char *own[] = { "org.w" };
        assert(sdbus_match_message(mm, "method_call", "i", "m", "/p", NULL, ":1.1", NULL, 0, ":1.2", own, 1));
        assert(!sdbus_match_message(mm, "method_return", NULL, NULL, NULL, NULL, ":1.1", NULL, 0, ":1.2", own, 1));
        assert(!sdbus_match_message(mm, "method_call", "i", "m", "/p", NULL, ":1.1", NULL, 0, ":1.3", NULL, 0));
        assert(sdbus_match_add(mm, "sender='org.w'") == 0);
        assert(sdbus_match_message(mm, "signal", "i", "s", "/p", NULL, ":1.2", own, 1, NULL, NULL, 0));
        assert(!sdbus_match_message(mm, "signal", "i", "s", "/p", NULL, ":1.9", NULL, 0, NULL, NULL, 0));
        sdbus_match_free(mm);
    }
    /* length limit: >1024 refused by add, but the restore path keeps it */
    {
        char big[SDBUS_MAX_MATCH_RULE_LEN + 64];
        strcpy(big, "type='signal',member='");
        size_t l = strlen(big);
        memset(big + l, 'X', SDBUS_MAX_MATCH_RULE_LEN);
        strcpy(big + l + SDBUS_MAX_MATCH_RULE_LEN, "'");
        sdbus_matchset *ml = sdbus_match_new();
        assert(sdbus_match_add(ml, big) == SDBUS_MATCH_TOO_LONG && ml->n == 0);
        assert(sdbus__match_append(ml, big, 0) == 0 && ml->n == 1);
        sdbus_match_free(ml);
    }
    /* keys (Charles audit 11-30 #7): the spec's are taken, anything else is
       refused as dbus-daemon refuses it -- ignored, it would only broaden */
    {
        sdbus_matchset *mk = sdbus_match_new();
        const char *ok[] = { "arg1='x'", "arg63='x'", "arg2path='/a/'", "arg0path='/a/'",
                             "eavesdrop='true'", "type='signal',arg9='y',arg10path='/'", NULL };
        const char *bad[] = { "bogus='x'", "arg64='x'", "arg01='x'", "arg1namespace='x'",
                              "arg='x'", "arg1pat='x'", "Interface='x'", "arg100='x'", NULL };
        for (int i = 0; ok[i]; i++) assert(sdbus_match_add(mk, ok[i]) == 0);
        for (int i = 0; bad[i]; i++) assert(sdbus_match_add(mk, bad[i]) == -1);
        /* a rule an older broker accepted is restored, its unknown key ignored */
        int n = mk->n;
        assert(sdbus__match_append(mk, "bogus='x',member='M'", 0) == 0 && mk->n == n + 1);
        sdbus_match_free(mk);

        /* destination=: broadcasts carry none, so such a rule matches no broadcast */
        sdbus_matchset *md = sdbus_match_new();
        assert(sdbus_match_add(md, "type='signal',destination=':1.5'") == 0);
        assert(sdbus_match_signal(md, "i", "M", "/p", ":1.6", NULL, 0, NULL) == 0);
        sdbus_match_free(md);

        /* arg0path=: equal, or one a '/'-ended prefix of the other */
        sdbus_matchset *mp = sdbus_match_new();
        assert(sdbus_match_add(mp, "arg0path='/aa/bb/'") == 0);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa/bb/") == 1);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa/bb/cc") == 1);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa/") == 1);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/") == 1);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa/b") == 0);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa/bbcc") == 0);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "/aa") == 0);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, NULL) == 0);
        assert(sdbus_match_signal(mp, "i", "M", "/p", "s", NULL, 0, "") == 0);   /* no underflow */
        assert(sdbus_match_message(mp, "signal", "i", "M", "/p", "/aa/bb/x", ":1.1", NULL, 0, NULL, NULL, 0));
        assert(!sdbus_match_message(mp, "signal", "i", "M", "/p", "/zz", ":1.1", NULL, 0, NULL, NULL, 0));
        sdbus_match_free(mp);
        sdbus_matchset *mq = sdbus_match_new();                 /* no trailing '/': no subtree */
        assert(sdbus_match_add(mq, "arg0path='/aa/bb'") == 0);
        assert(sdbus_match_signal(mq, "i", "M", "/p", "s", NULL, 0, "/aa/bb") == 1);
        assert(sdbus_match_signal(mq, "i", "M", "/p", "s", NULL, 0, "/aa/bb/cc") == 0);
        assert(sdbus_match_signal(mq, "i", "M", "/p", "s", NULL, 0, "/aa/") == 1);
        sdbus_match_free(mq);
        sdbus_matchset *me = sdbus_match_new();
        assert(sdbus_match_add(me, "arg0path=''") == 0);      /* empty: no prefix rule, no underflow */
        assert(sdbus_match_signal(me, "i", "M", "/p", "s", NULL, 0, "") == 1);
        assert(sdbus_match_signal(me, "i", "M", "/p", "s", NULL, 0, "/a") == 0);
        sdbus_match_free(me);
    }
    {   /* retained-memory accounting: what a rule costs the broker, refunded exactly */
        sdbus_matchset *ma = sdbus_match_new();
        const char *r1 = "type='signal',interface='a.B',member='C'";
        size_t c1 = sdbus_match_rule_cost(strlen(r1));
        assert(c1 >= sizeof(sdbus_match_rule) + 2 * strlen(r1));   /* raw copy + parsed copies */
        assert(sdbus_match_add(ma, r1) == 0 && ma->bytes == c1);
        assert(sdbus_match_add(ma, r1) == 0 && ma->bytes == 2 * c1);   /* a duplicate is stored twice */
        assert(sdbus_match_add(ma, "type='signal',bogus='x'") == -1 && ma->bytes == 2 * c1);
        char big[SDBUS_MAX_MATCH_RULE_LEN + 2];
        memset(big, 'a', sizeof big - 1); big[sizeof big - 1] = 0;
        assert(sdbus_match_add(ma, big) == SDBUS_MATCH_TOO_LONG && ma->bytes == 2 * c1);
        assert(sdbus_match_remove(ma, "type='nope'") == -1 && ma->bytes == 2 * c1);
        assert(sdbus_match_remove(ma, r1) == 0 && ma->bytes == c1);   /* one copy refunded */
        /* the refunded slot is really given back: the array shrinks with n */
        assert(malloc_usable_size(ma->rules) < 2 * sizeof(sdbus_match_rule));
        assert(ma->peak_n == 2 && ma->peak_bytes == 2 * c1);
        assert(sdbus_match_remove(ma, r1) == 0 && ma->bytes == 0 && ma->n == 0);
        assert(ma->peak_n == 2 && ma->peak_bytes == 2 * c1);
        sdbus_match_free(ma);
    }
    printf("all sdbus_match tests passed\n");
    return 0;
}
