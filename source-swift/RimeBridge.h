#ifndef RIME_BRIDGE_H
#define RIME_BRIDGE_H

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

bool rime_bridge_init(const char* shared_dir, const char* user_dir, const char* build_dir);
bool rime_bridge_process_key(int keycode, int mask);
bool rime_bridge_is_composing(void);
const char* rime_bridge_get_preedit(void);
const char* rime_bridge_get_commit(void);
int rime_bridge_get_candidate_count(void);
const char* rime_bridge_get_candidate(int index);
int rime_bridge_get_highlighted_index(void);
bool rime_bridge_select_candidate(int index);
void rime_bridge_clear(void);
void rime_bridge_sync_user_data(void);
void rime_bridge_cleanup(void);

#ifdef __cplusplus
}
#endif

#endif // RIME_BRIDGE_H
