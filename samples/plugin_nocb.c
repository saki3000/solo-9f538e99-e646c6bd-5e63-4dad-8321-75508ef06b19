/*
 * Incompatible grading-plugin build, deliberately missing qc_callback.
 *
 * It has a valid ELF build ID and even exports qc_callback_level, so it looks
 * like a plugin until the loader resolves the callback symbol.  Used by the
 * tests to reproduce "operators dropped the wrong file onto the live path":
 * the swap must fail, leave the old build loaded, and let the replay resume
 * once the correct build is put back.
 */

#include "plugin_api.h"

#define QC_BUILD_ID "nocb-20241209-badbad"

QC_EXPORT const char *qc_plugin_build_id(void) {
    return QC_BUILD_ID;
}

QC_EXPORT int qc_callback_level(void) {
    return 2;
}

/* No qc_callback export on purpose. */
