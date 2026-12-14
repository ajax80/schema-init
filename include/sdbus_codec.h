#ifndef SDBUS_CODEC_H
#define SDBUS_CODEC_H

/* Thin wrapper over libdbus, used ONLY as a wire codec: demarshal a byte buffer
   into a DBusMessage, expose the header fields the broker routes on, stamp the
   verified sender, and marshal back to bytes. All routing/policy/names live
   elsewhere. */

#include <dbus/dbus.h>
#include <stdlib.h>
#include <string.h>
#include "sdbus_wire.h"          /* sdbus_wire_msg + SDBUS_TYPE_* for the forward validator */

typedef struct {
    DBusMessage *msg;            /* owned; free with sdbus_msg_free */
    int type;                    /* DBUS_MESSAGE_TYPE_* */
    dbus_uint32_t serial;
    dbus_uint32_t reply_serial;
    int has_reply_serial;
    const char *destination, *path, *interface, *member, *signature, *error_name, *sender;
} sdbus_msg;

static inline void sdbus__msg_fill(sdbus_msg *out) {
    DBusMessage *m = out->msg;
    out->type        = dbus_message_get_type(m);
    out->serial      = dbus_message_get_serial(m);
    out->reply_serial = dbus_message_get_reply_serial(m);
    out->has_reply_serial = out->reply_serial != 0;
    out->destination = dbus_message_get_destination(m);
    out->path        = dbus_message_get_path(m);
    out->interface   = dbus_message_get_interface(m);
    out->member      = dbus_message_get_member(m);
    out->signature   = dbus_message_get_signature(m);
    out->error_name  = dbus_message_get_error_name(m);
    out->sender      = dbus_message_get_sender(m);
}

/* Demarshal one complete message from buf[0..len). Returns bytes consumed (>0),
   0 if a full message is not yet buffered, -1 on protocol error. */
static inline int sdbus_codec_take(const unsigned char *buf, int len, sdbus_msg *out) {
    memset(out, 0, sizeof *out);
    int needed = dbus_message_demarshal_bytes_needed((const char *)buf, len);
    if (needed < 0) return -1;
    if (needed == 0 || needed > len) return 0;   /* incomplete */
    DBusError err;
    dbus_error_init(&err);
    DBusMessage *m = dbus_message_demarshal((const char *)buf, needed, &err);
    if (!m) { dbus_error_free(&err); return -1; }
    out->msg = m;
    sdbus__msg_fill(out);
    return needed;
}

static inline void sdbus_msg_free(sdbus_msg *out) {
    if (out && out->msg) { dbus_message_unref(out->msg); out->msg = NULL; }
}

/* Stamp the verified unique sender, then marshal to a fresh malloc'd buffer the
   caller frees with free(). Returns 0 on success, -1 on failure. */
static inline int sdbus_codec_emit(sdbus_msg *m, const char *sender_unique,
                            unsigned char **bytes, int *len) {
    if (sender_unique && !dbus_message_set_sender(m->msg, sender_unique)) return -1;
    char *dbytes = NULL;
    int dlen = 0;
    if (!dbus_message_marshal(m->msg, &dbytes, &dlen)) return -1;
    unsigned char *copy = malloc(dlen);
    if (!copy) { dbus_free(dbytes); return -1; }
    memcpy(copy, dbytes, dlen);
    dbus_free(dbytes);
    *bytes = copy;
    *len = dlen;
    return 0;
}

/* Number of unix fds the message declares (count of 'h' in its signature).
   Authoritative fd relay is the event loop's job (SCM_RIGHTS); this reports how
   many the message expects so the loop knows what to attach. */
static inline int sdbus_msg_n_fds(const sdbus_msg *m) {
    int n = 0;
    const char *s = m->signature;
    if (!s) return 0;
    for (; *s; s++) if (*s == DBUS_TYPE_UNIX_FD) n++;
    return n;
}

/* Validate a message the broker is about to forward to another client. The wire
   parser has already checked the header's framing and field types; this adds the
   name-syntax and (for fd-free messages) body-vs-signature checks that stock
   dbus-daemon performs. Without this the broker relays garbage the sender crafted,
   and a peer's libdbus/sd-bus stack disconnects on receipt of a corrupt message —
   so one malformed signal (default policy permits signals) can drop every matching
   subscriber. fd-bearing messages cannot be demarshalled from bytes alone, so their
   body is left to the receiver; their header names are still checked here.
   Returns 1 if safe to forward, 0 if malformed. */
static inline int sdbus_wire_forwardable(const unsigned char *buf, int len,
                                         const sdbus_wire_msg *w) {
    if (w->path && !dbus_validate_path(w->path, NULL)) return 0;
    if (w->interface && !dbus_validate_interface(w->interface, NULL)) return 0;
    if (w->member && !dbus_validate_member(w->member, NULL)) return 0;
    if (w->error_name && !dbus_validate_error_name(w->error_name, NULL)) return 0;
    if (w->destination && !dbus_validate_bus_name(w->destination, NULL)) return 0;
    /* required members per type: a call/signal needs PATH+MEMBER, an error
       needs ERROR_NAME+REPLY_SERIAL, a return needs REPLY_SERIAL. */
    if (w->type == SDBUS_TYPE_METHOD_CALL || w->type == SDBUS_TYPE_SIGNAL) {
        if (!w->path || !w->member) return 0;
    } else if (w->type == SDBUS_TYPE_ERROR) {
        if (!w->error_name || !w->has_reply_serial) return 0;
    } else if (w->type == SDBUS_TYPE_METHOD_RETURN) {
        if (!w->has_reply_serial) return 0;
    } else {
        return 0;                                    /* unknown message type */
    }
    if (w->signature && !dbus_signature_validate(w->signature, NULL)) return 0;
    if (sdbus_wire_n_fds(w) > 0) return 1;           /* body opaque; header vetted */
    DBusError e; dbus_error_init(&e);
    int needed = dbus_message_demarshal_bytes_needed((const char *)buf, len);
    if (needed != len) return 0;                     /* one whole message expected */
    DBusMessage *m = dbus_message_demarshal((const char *)buf, len, &e);
    if (!m) { dbus_error_free(&e); return 0; }
    dbus_message_unref(m);
    return 1;
}

#endif
