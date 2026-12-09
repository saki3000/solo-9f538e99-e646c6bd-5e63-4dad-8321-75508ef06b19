/*
 * Quality-control grading plugin, build v1.
 *
 * The hot-reload "path" is this .so file.  A new build is installed by
 * atomically replacing the file at the path (rename over it), so every
 * already-dlopen()ed handle keeps pointing at the old inode and therefore at
 * this build's text.  This is the surprising part the diagnostic API has to
 * report faithfully: an in-flight batch that completes after the swap still
 * ran v1.
 *
 * The callback address is a function pointer into the loaded object.  Its
 * callback_level() symbol returns the grading level stamped into the build.
 */

#include "plugin_api.h"

#define QC_BUILD_ID "v1-20241105-ab12cd"

QC_EXPORT const char *qc_plugin_build_id(void) {
    return QC_BUILD_ID;
}

QC_EXPORT const char *qc_plugin_note(void) {
    return "grading plugin build v1 (cold path)";
}

QC_EXPORT int qc_callback_level(void) {
    return 2;
}

QC_EXPORT int qc_callback(int batch_no) {
    /* Real grading work would live here.  The diagnostic harness never calls
     * this; it records the address instead. */
    return batch_no + qc_callback_level();
}
