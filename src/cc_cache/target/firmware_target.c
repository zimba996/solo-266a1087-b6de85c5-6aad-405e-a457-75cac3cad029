/*
 * Built-in firmware compilation target.
 *
 * This source is fixed for every pipeline submission. Only the submitted
 * headers (board and common, merged with board precedence) vary between
 * builds. The service generates two headers next to this file:
 *
 *   _effective_headers.h  - #includes every surviving header (one per name)
 *   _cc_macro_refs.h      - references every macro so its value is embedded
 *                           in the object and an undefined reference fails
 *                           the build instead of being silently ignored
 *
 * The produced object therefore changes iff the effective header set, its
 * contents, the toolchain flags or this source change.
 */
#include "_effective_headers.h"
#include "_cc_macro_refs.h"

/* Stable exported entry point so every object carries a real text symbol. */
int firmware_entry(void) {
    return 0x43435f4f; /* "CC_O" */
}
