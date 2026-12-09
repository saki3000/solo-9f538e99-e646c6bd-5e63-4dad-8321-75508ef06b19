/*
 * Quality-control grading plugin, build v2.
 *
 * Same file name, same exported symbols and the same callback level as v1 --
 * deliberately, because that is what makes the hot swap ambiguous to an
 * operator.  The only reliable way to tell the two builds apart is the build
 * ID in the ELF's .note.gnu.build-id section, which the diagnostic API reads
 * back from the actual file that was dlopen()ed.
 */

#include "plugin_api.h"

#define QC_BUILD_ID "v2-20241202-feed99"

QC_EXPORT const char *qc_plugin_build_id(void) {
    return QC_BUILD_ID;
}

QC_EXPORT const char *qc_plugin_note(void) {
    return "grading plugin build v2 (hot path)";
}

QC_EXPORT int qc_callback_level(void) {
    return 2;
}

QC_EXPORT int qc_callback(int batch_no) {
    return batch_no + qc_callback_level();
}
