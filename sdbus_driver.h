#ifndef SDBUS_DRIVER_H
#define SDBUS_DRIVER_H

/* The org.freedesktop.DBus driver object. Handles a method_call addressed to
   org.freedesktop.DBus from connection c: mutates the name registry / c's match
   set, marshals a method_return (or error) into c->out, and emits ownership
   transitions through the broadcast callback. Returns 0 if handled, -1 if the
   member is unknown (caller synthesizes UnknownMethod). StartServiceByName,
   ReloadConfig and UpdateActivationEnvironment touch broker state and are
   intercepted in schema-dbus.c before this is reached. */

#include <dbus/dbus.h>
#include "sdbus_codec.h"
#include "sdbus_names.h"
#include "sdbus_conn.h"
#include "sdbus_activate.h"
#include "sdbus_policy.h"
#include <string.h>
#include <unistd.h>

#define SDBUS_DRIVER_NAME "org.freedesktop.DBus"
#define SDBUS_DRIVER_PATH "/org/freedesktop/DBus"
#define SDBUS_STATS_IFACE "org.freedesktop.DBus.Debug.Stats"

static const char sdbus__driver_introspect_xml[] =
    DBUS_INTROSPECT_1_0_XML_DOCTYPE_DECL_NODE
    "<node>\n"
    " <interface name=\"org.freedesktop.DBus\">\n"
    "  <method name=\"Hello\"><arg direction=\"out\" type=\"s\"/></method>\n"
    "  <method name=\"RequestName\"><arg direction=\"in\" type=\"s\"/><arg direction=\"in\" type=\"u\"/><arg direction=\"out\" type=\"u\"/></method>\n"
    "  <method name=\"ReleaseName\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"u\"/></method>\n"
    "  <method name=\"StartServiceByName\"><arg direction=\"in\" type=\"s\"/><arg direction=\"in\" type=\"u\"/><arg direction=\"out\" type=\"u\"/></method>\n"
    "  <method name=\"UpdateActivationEnvironment\"><arg direction=\"in\" type=\"a{ss}\"/></method>\n"
    "  <method name=\"NameHasOwner\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"b\"/></method>\n"
    "  <method name=\"ListNames\"><arg direction=\"out\" type=\"as\"/></method>\n"
    "  <method name=\"ListActivatableNames\"><arg direction=\"out\" type=\"as\"/></method>\n"
    "  <method name=\"AddMatch\"><arg direction=\"in\" type=\"s\"/></method>\n"
    "  <method name=\"RemoveMatch\"><arg direction=\"in\" type=\"s\"/></method>\n"
    "  <method name=\"GetNameOwner\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"s\"/></method>\n"
    "  <method name=\"ListQueuedOwners\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"as\"/></method>\n"
    "  <method name=\"GetConnectionUnixUser\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"u\"/></method>\n"
    "  <method name=\"GetConnectionUnixProcessID\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"u\"/></method>\n"
    "  <method name=\"GetConnectionCredentials\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"a{sv}\"/></method>\n"
    "  <method name=\"ReloadConfig\"/>\n"
    "  <method name=\"GetId\"><arg direction=\"out\" type=\"s\"/></method>\n"
    "  <property name=\"Features\" type=\"as\" access=\"read\"/>\n"
    "  <property name=\"Interfaces\" type=\"as\" access=\"read\"/>\n"
    "  <signal name=\"NameOwnerChanged\"><arg type=\"s\"/><arg type=\"s\"/><arg type=\"s\"/></signal>\n"
    "  <signal name=\"NameLost\"><arg type=\"s\"/></signal>\n"
    "  <signal name=\"NameAcquired\"><arg type=\"s\"/></signal>\n"
    " </interface>\n"
    " <interface name=\"org.freedesktop.DBus.Monitoring\">\n"
    "  <method name=\"BecomeMonitor\"><arg direction=\"in\" type=\"as\"/><arg direction=\"in\" type=\"u\"/></method>\n"
    " </interface>\n"
    " <interface name=\"org.freedesktop.DBus.Debug.Stats\">\n"
    "  <method name=\"GetStats\"><arg direction=\"out\" type=\"a{sv}\"/></method>\n"
    "  <method name=\"GetConnectionStats\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"a{sv}\"/></method>\n"
    " </interface>\n"
    " <interface name=\"org.freedesktop.DBus.Properties\">\n"
    "  <method name=\"Get\"><arg direction=\"in\" type=\"s\"/><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"v\"/></method>\n"
    "  <method name=\"GetAll\"><arg direction=\"in\" type=\"s\"/><arg direction=\"out\" type=\"a{sv}\"/></method>\n"
    "  <method name=\"Set\"><arg direction=\"in\" type=\"s\"/><arg direction=\"in\" type=\"s\"/><arg direction=\"in\" type=\"v\"/></method>\n"
    " </interface>\n"
    " <interface name=\"org.freedesktop.DBus.Introspectable\">\n"
    "  <method name=\"Introspect\"><arg direction=\"out\" type=\"s\"/></method>\n"
    " </interface>\n"
    " <interface name=\"org.freedesktop.DBus.Peer\">\n"
    "  <method name=\"GetMachineId\"><arg direction=\"out\" type=\"s\"/></method>\n"
    "  <method name=\"Ping\"/>\n"
    " </interface>\n"
    "</node>\n";

/* the driver's read-only properties: Features is empty; Interfaces names the
   optional interfaces beyond org.freedesktop.DBus itself */
static inline void sdbus__append_prop_variant(DBusMessageIter *it, const char *prop) {
    static const char *ifaces[] = { "org.freedesktop.DBus.Monitoring", SDBUS_STATS_IFACE };
    DBusMessageIter var, arr;
    dbus_message_iter_open_container(it, DBUS_TYPE_VARIANT, "as", &var);
    dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "s", &arr);
    if (!strcmp(prop, "Interfaces"))
        for (unsigned i = 0; i < sizeof ifaces / sizeof *ifaces; i++)
            dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &ifaces[i]);
    dbus_message_iter_close_container(&var, &arr);
    dbus_message_iter_close_container(it, &var);
}
static inline int sdbus__is_driver_prop(const char *p) {
    return p && (!strcmp(p, "Features") || !strcmp(p, "Interfaces"));
}

typedef void (*sdbus_broadcast_fn)(void *ctx, sdbus_transition *t, int n);

static inline void sdbus__driver_emit(sdbus_conn *c, DBusMessage *reply) {
    static dbus_uint32_t driver_serial;   /* marshalling requires a nonzero serial */
    dbus_message_set_serial(reply, ++driver_serial);
    dbus_message_set_sender(reply, SDBUS_DRIVER_NAME);
    if (c->unique) dbus_message_set_destination(reply, c->unique);
    char *bytes = NULL; int len = 0;
    if (dbus_message_marshal(reply, &bytes, &len)) {
        sdbus_conn_out_append(c, bytes, len);
        dbus_free(bytes);
    }
    dbus_message_unref(reply);
}

static inline sdbus_conn *sdbus__conn_by_id(sdbus_conn **all, int n_all, int id) {
    for (int i = 0; i < n_all; i++) if (all[i]->id == id) return all[i];
    return NULL;
}

/* Resolve a bus name (unique ":1.N" or well-known) to a conn_id, or -1. */
static inline int sdbus__resolve_conn_id(sdbus_names *names, sdbus_conn **all,
                                         int n_all, const char *name) {
    if (!name) return -1;
    for (int i = 0; i < n_all; i++)
        if (all[i]->unique && !strcmp(all[i]->unique, name)) return all[i]->id;
    return sdbus_names_owner(names, name);
}

static inline void sdbus__reply_uint32(sdbus_conn *c, DBusMessage *call, dbus_uint32_t v) {
    DBusMessage *r = dbus_message_new_method_return(call);
    dbus_message_append_args(r, DBUS_TYPE_UINT32, &v, DBUS_TYPE_INVALID);
    sdbus__driver_emit(c, r);
}
static inline void sdbus__reply_string(sdbus_conn *c, DBusMessage *call, const char *s) {
    DBusMessage *r = dbus_message_new_method_return(call);
    dbus_message_append_args(r, DBUS_TYPE_STRING, &s, DBUS_TYPE_INVALID);
    sdbus__driver_emit(c, r);
}
static inline void sdbus__reply_bool(sdbus_conn *c, DBusMessage *call, int b) {
    dbus_bool_t v = b ? TRUE : FALSE;
    DBusMessage *r = dbus_message_new_method_return(call);
    dbus_message_append_args(r, DBUS_TYPE_BOOLEAN, &v, DBUS_TYPE_INVALID);
    sdbus__driver_emit(c, r);
}
static inline void sdbus__reply_empty(sdbus_conn *c, DBusMessage *call) {
    sdbus__driver_emit(c, dbus_message_new_method_return(call));
}
static inline void sdbus__reply_error(sdbus_conn *c, DBusMessage *call,
                                      const char *name, const char *msg) {
    sdbus__driver_emit(c, dbus_message_new_error(call, name, msg));
}
static inline void sdbus__reply_strv(sdbus_conn *c, DBusMessage *call,
                                     const char **v, int n) {
    DBusMessage *r = dbus_message_new_method_return(call);
    DBusMessageIter it, arr;
    dbus_message_iter_init_append(r, &it);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "s", &arr);
    for (int i = 0; i < n; i++)
        dbus_message_iter_append_basic(&arr, DBUS_TYPE_STRING, &v[i]);
    dbus_message_iter_close_container(&it, &arr);
    sdbus__driver_emit(c, r);
}

/* one a{sv} entry whose value is a single uint32 wrapped in a variant */
static inline void sdbus__cred_u32(DBusMessageIter *arr, const char *key, dbus_uint32_t v) {
    DBusMessageIter ent, var;
    dbus_message_iter_open_container(arr, DBUS_TYPE_DICT_ENTRY, NULL, &ent);
    dbus_message_iter_append_basic(&ent, DBUS_TYPE_STRING, &key);
    dbus_message_iter_open_container(&ent, DBUS_TYPE_VARIANT, "u", &var);
    dbus_message_iter_append_basic(&var, DBUS_TYPE_UINT32, &v);
    dbus_message_iter_close_container(&ent, &var);
    dbus_message_iter_close_container(arr, &ent);
}

/* one a{sv} entry whose value is an array of uint32 (au) wrapped in a variant */
static inline void sdbus__cred_au(DBusMessageIter *arr, const char *key,
                                  const int *ids, int n) {
    DBusMessageIter ent, var, au;
    dbus_message_iter_open_container(arr, DBUS_TYPE_DICT_ENTRY, NULL, &ent);
    dbus_message_iter_append_basic(&ent, DBUS_TYPE_STRING, &key);
    dbus_message_iter_open_container(&ent, DBUS_TYPE_VARIANT, "au", &var);
    dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "u", &au);
    for (int i = 0; i < n; i++) {
        dbus_uint32_t g = (dbus_uint32_t)ids[i];
        dbus_message_iter_append_basic(&au, DBUS_TYPE_UINT32, &g);
    }
    dbus_message_iter_close_container(&var, &au);
    dbus_message_iter_close_container(&ent, &var);
    dbus_message_iter_close_container(arr, &ent);
}

/* GetConnectionCredentials reply: a{sv} of UnixUserID, ProcessID, UnixGroupIDs
   (the fields SO_PEERCRED + getgrouplist give us; no LinuxSecurityLabel). */
static inline void sdbus__reply_credentials(sdbus_conn *c, DBusMessage *call, sdbus_conn *o) {
    DBusMessage *r = dbus_message_new_method_return(call);
    DBusMessageIter it, arr;
    dbus_message_iter_init_append(r, &it);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &arr);
    sdbus__cred_u32(&arr, "UnixUserID", (dbus_uint32_t)o->uid);
    sdbus__cred_u32(&arr, "ProcessID", (dbus_uint32_t)o->pid);
    if (o->n_gids > 0) sdbus__cred_au(&arr, "UnixGroupIDs", o->gids, o->n_gids);
    dbus_message_iter_close_container(&it, &arr);
    sdbus__driver_emit(c, r);
}

/* a conn's match rules (AddMatch and BecomeMonitor sets) for Debug.Stats */
typedef struct { dbus_uint32_t rules, bytes, peak_rules, peak_bytes; } sdbus__mstat;
static inline dbus_uint32_t sdbus__sat32(size_t v) { return v > 0xffffffffu ? 0xffffffffu : (dbus_uint32_t)v; }
static inline sdbus__mstat sdbus__conn_mstat(const sdbus_conn *o) {
    size_t r = 0, b = 0, pr = 0, pb = 0;
    const sdbus_matchset *sets[2] = { o->matches, o->mon_matches };
    for (int i = 0; i < 2; i++)
        if (sets[i]) { r += sets[i]->n; b += sets[i]->bytes; pr += sets[i]->peak_n; pb += sets[i]->peak_bytes; }
    sdbus__mstat s = { sdbus__sat32(r), sdbus__sat32(b), sdbus__sat32(pr), sdbus__sat32(pb) };
    return s;
}

static inline int sdbus__by_uid(const void *a, const void *b) {
    uid_t x = sdbus_conn_principal(*(sdbus_conn *const *)a), y = sdbus_conn_principal(*(sdbus_conn *const *)b);
    return (x > y) - (x < y);
}

/* org.freedesktop.DBus.Debug.Stats: rule counts and retained bytes, per conn
   (GetConnectionStats) and per bus with a per-uid breakdown (GetStats: Users is
   uid -> connections, rules, bytes, sum of the conns' peak bytes, where uid is
   the accounting principal the quotas are kept by, so a subordinate uid's usage
   shows under its owner; pre-auth conns
   are only counted, as IncompleteConnections). Root or the bus owner only: it
   inventories every client. Peaks cover the time since the broker last started
   or re-exec'd, and a conn's AddMatch peak is dropped when it becomes a monitor. */
static inline int sdbus__driver_stats(sdbus_conn *c, DBusMessage *m, const char *member,
                                      sdbus_names *names, sdbus_conn **all, int n_all) {
    int conn = !strcmp(member, "GetConnectionStats");
    if (!conn && strcmp(member, "GetStats")) return -1;
    if (!(c->uid == 0 || (uid_t)c->uid == getuid())) {
        sdbus__reply_error(c, m, DBUS_ERROR_ACCESS_DENIED, "Debug.Stats not permitted");
        return 0;
    }
    sdbus_conn *o = NULL;
    if (conn) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "args");
            return 0;
        }
        int oid = sdbus__resolve_conn_id(names, all, n_all, name);
        o = oid >= 0 ? sdbus__conn_by_id(all, n_all, oid) : NULL;
        if (!o) { sdbus__reply_error(c, m, DBUS_ERROR_NAME_HAS_NO_OWNER, "no owner"); return 0; }
    }
    DBusMessage *r = dbus_message_new_method_return(m);
    DBusMessageIter it, arr;
    dbus_message_iter_init_append(r, &it);
    dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &arr);
    if (conn) {
        sdbus__mstat s = sdbus__conn_mstat(o);
        sdbus__cred_u32(&arr, "UnixUserID", (dbus_uint32_t)o->uid);
        sdbus__cred_u32(&arr, "MatchRules", s.rules);
        sdbus__cred_u32(&arr, "MatchBytes", s.bytes);
        sdbus__cred_u32(&arr, "PeakMatchRules", s.peak_rules);
        sdbus__cred_u32(&arr, "PeakMatchBytes", s.peak_bytes);
    } else {
        size_t tr = 0, tb = 0; int na = 0;
        sdbus_conn **v = malloc((n_all ? n_all : 1) * sizeof *v);
        for (int i = 0; i < n_all; i++) {
            if (!all[i]->authed) continue;
            v[na++] = all[i];
            sdbus__mstat s = sdbus__conn_mstat(all[i]); tr += s.rules; tb += s.bytes;
        }
        qsort(v, na, sizeof *v, sdbus__by_uid);   /* one pass per uid group below */
        sdbus__cred_u32(&arr, "ActiveConnections", (dbus_uint32_t)na);
        sdbus__cred_u32(&arr, "IncompleteConnections", (dbus_uint32_t)(n_all - na));
        sdbus__cred_u32(&arr, "MatchRules", sdbus__sat32(tr));
        sdbus__cred_u32(&arr, "MatchBytes", sdbus__sat32(tb));
        DBusMessageIter ent, var, users, ue, st;
        const char *key = "Users";
        dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &ent);
        dbus_message_iter_append_basic(&ent, DBUS_TYPE_STRING, &key);
        dbus_message_iter_open_container(&ent, DBUS_TYPE_VARIANT, "a{u(uuuu)}", &var);
        dbus_message_iter_open_container(&var, DBUS_TYPE_ARRAY, "{u(uuuu)}", &users);
        for (int i = 0, j; i < na; i = j) {
            size_t row[4] = {0};
            for (j = i; j < na && sdbus_conn_principal(v[j]) == sdbus_conn_principal(v[i]); j++) {
                sdbus__mstat s = sdbus__conn_mstat(v[j]);
                row[0]++; row[1] += s.rules; row[2] += s.bytes; row[3] += s.peak_bytes;
            }
            dbus_uint32_t u = (dbus_uint32_t)sdbus_conn_principal(v[i]);
            dbus_message_iter_open_container(&users, DBUS_TYPE_DICT_ENTRY, NULL, &ue);
            dbus_message_iter_append_basic(&ue, DBUS_TYPE_UINT32, &u);
            dbus_message_iter_open_container(&ue, DBUS_TYPE_STRUCT, NULL, &st);
            for (int k = 0; k < 4; k++) { dbus_uint32_t v = sdbus__sat32(row[k]); dbus_message_iter_append_basic(&st, DBUS_TYPE_UINT32, &v); }
            dbus_message_iter_close_container(&ue, &st);
            dbus_message_iter_close_container(&users, &ue);
        }
        dbus_message_iter_close_container(&var, &users);
        dbus_message_iter_close_container(&ent, &var);
        dbus_message_iter_close_container(&arr, &ent);
        free(v);
    }
    dbus_message_iter_close_container(&it, &arr);
    sdbus__driver_emit(c, r);
    return 0;
}

static inline int sdbus_driver_dispatch(sdbus_msg *call, sdbus_conn *c,
        sdbus_names *names, sdbus_conn **all, int n_all,
        const sdbus_svctab *svctab, const sdbus_policy *policy,
        sdbus_broadcast_fn broadcast, void *ctx) {
    DBusMessage *m = call->msg;
    const char *member = call->member;
    const char *iface = dbus_message_get_interface(m);
    if (!member) return -1;

    if (!strcmp(member, "Introspect") &&
        (!iface || !strcmp(iface, "org.freedesktop.DBus.Introspectable"))) {
        sdbus__reply_string(c, m, sdbus__driver_introspect_xml);
        return 0;
    }
    if ((iface && !strcmp(iface, SDBUS_STATS_IFACE)) ||
        (!iface && (!strcmp(member, "GetStats") || !strcmp(member, "GetConnectionStats"))))
        return sdbus__driver_stats(c, m, member, names, all, n_all);
    if (iface && !strcmp(iface, "org.freedesktop.DBus.Properties")) {
        const char *pif = NULL, *prop = NULL;
        DBusError e; dbus_error_init(&e);
        if (!strcmp(member, "GetAll")) {
            if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &pif, DBUS_TYPE_INVALID)) {
                dbus_error_free(&e);
                sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "GetAll args");
                return 0;
            }
            DBusMessage *r = dbus_message_new_method_return(m);
            DBusMessageIter it, arr, ent;
            dbus_message_iter_init_append(r, &it);
            dbus_message_iter_open_container(&it, DBUS_TYPE_ARRAY, "{sv}", &arr);
            if (!*pif || !strcmp(pif, SDBUS_DRIVER_NAME)) {
                static const char *props[] = { "Features", "Interfaces" };
                for (int i = 0; i < 2; i++) {
                    dbus_message_iter_open_container(&arr, DBUS_TYPE_DICT_ENTRY, NULL, &ent);
                    dbus_message_iter_append_basic(&ent, DBUS_TYPE_STRING, &props[i]);
                    sdbus__append_prop_variant(&ent, props[i]);
                    dbus_message_iter_close_container(&arr, &ent);
                }
            }
            dbus_message_iter_close_container(&it, &arr);
            sdbus__driver_emit(c, r);
            return 0;
        }
        if (!strcmp(member, "Get") || !strcmp(member, "Set")) {
            if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &pif,
                                       DBUS_TYPE_STRING, &prop, DBUS_TYPE_INVALID)) {
                dbus_error_free(&e);
                sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "Get/Set args");
                return 0;
            }
            int known = (!*pif || !strcmp(pif, SDBUS_DRIVER_NAME)) && sdbus__is_driver_prop(prop);
            if (!known) {
                sdbus__reply_error(c, m, DBUS_ERROR_UNKNOWN_PROPERTY, "no such property");
            } else if (!strcmp(member, "Set")) {
                sdbus__reply_error(c, m, DBUS_ERROR_PROPERTY_READ_ONLY, "property is read-only");
            } else {
                DBusMessage *r = dbus_message_new_method_return(m);
                DBusMessageIter it;
                dbus_message_iter_init_append(r, &it);
                sdbus__append_prop_variant(&it, prop);
                sdbus__driver_emit(c, r);
            }
            return 0;
        }
        return -1;
    }

    /* org.freedesktop.DBus.Peer */
    if (!strcmp(member, "Ping")) { sdbus__reply_empty(c, m); return 0; }
    if (!strcmp(member, "GetMachineId")) {
        char *id = dbus_get_local_machine_id();
        sdbus__reply_string(c, m, id ? id : "");
        if (id) dbus_free(id);
        return 0;
    }

    if (!strcmp(member, "Hello")) {
        if (!c->unique) c->unique = sdbus_names_alloc_unique(names, c->id);
        c->said_hello = 1;
        sdbus__reply_string(c, m, c->unique);
        return 0;
    }
    if (!strcmp(member, "GetId")) {
        char *id = dbus_get_local_machine_id();
        sdbus__reply_string(c, m, id ? id : "");
        if (id) dbus_free(id);
        return 0;
    }
    if (!strcmp(member, "RequestName")) {
        const char *name = NULL; dbus_uint32_t flags = 0;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name,
                                   DBUS_TYPE_UINT32, &flags, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "RequestName args");
            return 0;
        }
        if (name[0] == ':' || !strcmp(name, SDBUS_DRIVER_NAME)) {
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "cannot own a unique name or the bus name");
            return 0;
        }
        /* the busconfig <allow own=...>/<deny own=...> rules: without this any
           local user could claim a system service's name while it is not running */
        if (policy) {
            sdbus_req req = { .op = "own", .uid = (int)c->uid, .gids = c->gids,
                              .n_gids = c->n_gids, .name = name };
            if (strcmp(sdbus_policy_eval(policy, &req), SDBUS_ALLOW) != 0) {
                sdbus__reply_error(c, m, DBUS_ERROR_ACCESS_DENIED,
                                   "not allowed to own this name by security policy");
                return 0;
            }
        }
        /* cap names per connection, but only when this request would add a new
           holding (a re-request of a name we already hold just updates flags) */
        if (!sdbus_names_holds(names, c->id, name) &&
            sdbus_names_count_held(names, c->id) >= SDBUS_MAX_NAMES_PER_CONN) {
            sdbus__reply_error(c, m, DBUS_ERROR_LIMITS_EXCEEDED,
                               "max names per connection exceeded");
            return 0;
        }
        sdbus_transition t[1]; int nt = 0;
        int rc = sdbus_names_request(names, c->id, name, flags, t, &nt);
        if (nt && broadcast) broadcast(ctx, t, nt);
        sdbus__reply_uint32(c, m, (dbus_uint32_t)rc);
        return 0;
    }
    if (!strcmp(member, "ReleaseName")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "ReleaseName args");
            return 0;
        }
        sdbus_transition t[1]; int nt = 0;
        int rc = sdbus_names_release(names, c->id, name, t, &nt);
        if (nt && broadcast) broadcast(ctx, t, nt);
        sdbus__reply_uint32(c, m, (dbus_uint32_t)rc);
        return 0;
    }
    if (!strcmp(member, "NameHasOwner")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "NameHasOwner args");
            return 0;
        }
        int has = !strcmp(name, SDBUS_DRIVER_NAME) ||
                  sdbus__resolve_conn_id(names, all, n_all, name) >= 0;
        sdbus__reply_bool(c, m, has);
        return 0;
    }
    if (!strcmp(member, "GetNameOwner")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "GetNameOwner args");
            return 0;
        }
        if (!strcmp(name, SDBUS_DRIVER_NAME)) { sdbus__reply_string(c, m, SDBUS_DRIVER_NAME); return 0; }
        int oid = sdbus__resolve_conn_id(names, all, n_all, name);
        if (oid < 0) { sdbus__reply_error(c, m, DBUS_ERROR_NAME_HAS_NO_OWNER, "no owner"); return 0; }
        sdbus_conn *o = sdbus__conn_by_id(all, n_all, oid);
        sdbus__reply_string(c, m, o && o->unique ? o->unique : name);
        return 0;
    }
    if (!strcmp(member, "ListNames") || !strcmp(member, "ListActivatableNames")) {
        const char **v = NULL; int n = 0;
        const char *self = SDBUS_DRIVER_NAME;
        v = realloc(v, (n + 1) * sizeof *v); v[n++] = self;
        if (!strcmp(member, "ListNames")) {
            for (int i = 0; i < n_all; i++)
                if (all[i]->unique) { v = realloc(v, (n + 1) * sizeof *v); v[n++] = all[i]->unique; }
            const char **owned; int oc = sdbus_names_list(names, &owned);
            for (int i = 0; i < oc; i++) { v = realloc(v, (n + 1) * sizeof *v); v[n++] = owned[i]; }
            free(owned);
        } else if (svctab) {
            for (int i = 0; i < svctab->n; i++) {
                v = realloc(v, (n + 1) * sizeof *v); v[n++] = svctab->v[i].name;
            }
        }
        sdbus__reply_strv(c, m, v, n);
        free(v);
        return 0;
    }
    if (!strcmp(member, "ListQueuedOwners")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "ListQueuedOwners args");
            return 0;
        }
        if (!strcmp(name, SDBUS_DRIVER_NAME)) {
            const char *self = SDBUS_DRIVER_NAME;
            sdbus__reply_strv(c, m, &self, 1);
            return 0;
        }
        sdbus_name_ent *ne = name[0] == ':' ? NULL : sdbus__name_find(names, name);
        if (!ne || ne->n_holders == 0) {
            int oid = name[0] == ':' ? sdbus__resolve_conn_id(names, all, n_all, name) : -1;
            if (oid < 0) { sdbus__reply_error(c, m, DBUS_ERROR_NAME_HAS_NO_OWNER, "no owner"); return 0; }
            sdbus__reply_strv(c, m, &name, 1);
            return 0;
        }
        const char **v = malloc(ne->n_holders * sizeof *v);
        int n = 0;
        for (int i = 0; i < ne->n_holders; i++) {
            const char *u = sdbus_names_unique(names, ne->holders[i].conn_id);
            if (u) v[n++] = u;
        }
        sdbus__reply_strv(c, m, v, n);
        free(v);
        return 0;
    }
    if (!strcmp(member, "AddMatch")) {
        const char *rule = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &rule, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "AddMatch args");
            return 0;
        }
        if (!c->matches) c->matches = sdbus_match_new();
        if (c->matches->n >= SDBUS_MAX_MATCH_RULES) {
            sdbus__reply_error(c, m, DBUS_ERROR_LIMITS_EXCEEDED, "too many match rules");
            return 0;
        }
        /* the quota is checked before the rule is stored, so a refused rule leaves
           the accounting as it was; a malformed rule is reported as one first */
        size_t rlen = strlen(rule);
        if (rlen <= SDBUS_MAX_MATCH_RULE_LEN) {
            sdbus_match_rule probe;
            if (sdbus__parse_rule(rule, &probe, 1) != 0) {
                sdbus__reply_error(c, m, DBUS_ERROR_MATCH_RULE_INVALID, "invalid match rule");
                return 0;
            }
            sdbus__rule_clear(&probe);
            if (sdbus_mquota_refuses(c, sdbus_match_rule_cost(rlen))) {
                sdbus_mquota_sync(c);                /* drop the empty slot refuses() made */
                sdbus__reply_error(c, m, DBUS_ERROR_LIMITS_EXCEEDED, "match rule memory quota exceeded");
                return 0;
            }
        }
        int ar = sdbus_match_add(c->matches, rule);
        sdbus_mquota_sync(c);
        if (ar == SDBUS_MATCH_TOO_LONG) {
            sdbus__reply_error(c, m, DBUS_ERROR_LIMITS_EXCEEDED, "match rule too long");
            return 0;
        }
        if (ar != 0) {
            sdbus__reply_error(c, m, DBUS_ERROR_MATCH_RULE_INVALID, "invalid match rule");
            return 0;
        }
        sdbus__reply_empty(c, m);
        return 0;
    }
    if (!strcmp(member, "RemoveMatch")) {
        const char *rule = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &rule, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "RemoveMatch args");
            return 0;
        }
        if (!c->matches || sdbus_match_remove(c->matches, rule) != 0)
            sdbus__reply_error(c, m, DBUS_ERROR_MATCH_RULE_NOT_FOUND, "no such match rule");
        else {
            sdbus_mquota_sync(c);
            sdbus__reply_empty(c, m);
        }
        return 0;
    }
    if (!strcmp(member, "GetConnectionUnixUser") ||
        !strcmp(member, "GetConnectionUnixProcessID")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "args");
            return 0;
        }
        int oid = sdbus__resolve_conn_id(names, all, n_all, name);
        sdbus_conn *o = oid >= 0 ? sdbus__conn_by_id(all, n_all, oid) : NULL;
        if (!o) { sdbus__reply_error(c, m, DBUS_ERROR_NAME_HAS_NO_OWNER, "no owner"); return 0; }
        dbus_uint32_t val = !strcmp(member, "GetConnectionUnixUser")
                          ? (dbus_uint32_t)o->uid : (dbus_uint32_t)o->pid;
        sdbus__reply_uint32(c, m, val);
        return 0;
    }
    if (!strcmp(member, "GetConnectionCredentials")) {
        const char *name = NULL;
        DBusError e; dbus_error_init(&e);
        if (!dbus_message_get_args(m, &e, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID)) {
            dbus_error_free(&e);
            sdbus__reply_error(c, m, DBUS_ERROR_INVALID_ARGS, "args");
            return 0;
        }
        int oid = sdbus__resolve_conn_id(names, all, n_all, name);
        sdbus_conn *o = oid >= 0 ? sdbus__conn_by_id(all, n_all, oid) : NULL;
        if (!o) { sdbus__reply_error(c, m, DBUS_ERROR_NAME_HAS_NO_OWNER, "no owner"); return 0; }
        sdbus__reply_credentials(c, m, o);
        return 0;
    }
    return -1;   /* unknown member */
}

#endif
