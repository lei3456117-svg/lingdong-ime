#include "dict_engine.h"

#include <algorithm>
#include <cctype>
#include <cstdio>
#include <cstring>
#include <map>
#include <thread>
#include <windows.h>

static std::string ReplaceAll(std::string s, const char* from, const char* to) {
    if (!*from) return s;
    size_t pos = 0;
    const size_t flen = strlen(from), tlen = strlen(to);
    while ((pos = s.find(from, pos)) != std::string::npos) {
        s.replace(pos, flen, to);
        pos += tlen;
    }
    return s;
}

std::string DictEngine::Norm(const std::string& s0) {
    std::string s = ReplaceAll(s0, "zh", "z");
    s = ReplaceAll(s, "ch", "c");
    s = ReplaceAll(s, "sh", "s");
    static const char* pairs[][2] = {
        {"iang", "ian"}, {"uang", "uan"}, {"ang", "an"}, {"eng", "en"}, {"ing", "in"}
    };
    for (auto& p : pairs) s = ReplaceAll(s, p[0], p[1]);
    return s;
}

std::string DictEngine::ToLowerAscii(std::wstring s) {
    std::string out;
    out.reserve(s.size());
    for (wchar_t c : s) {
        if (c >= L'A' && c <= L'Z') out.push_back(char(c - L'A' + L'a'));
        else if (c >= 0 && c <= 0x7F) out.push_back(char(c));
    }
    return out;
}

DictEngine& DictEngine::Instance() {
    // 故意不析构（进程级单例直接泄漏，退出时由系统回收）。
    // 析构函数会 UnmapViewOfFile，而 BuildBloomAsync 的 detached 线程可能仍在扫
    // m_base —— 宿主关闭时先 unmap 再让线程读，就是每次退出都 0xC0000005
    // （HEAD 版本实测必现，探针 ExitProcess 可绕过、正常 return 必崩）。
    static DictEngine* inst = new DictEngine();
    return *inst;
}

DictEngine::~DictEngine() {
    if (m_base) { UnmapViewOfFile(m_base); m_base = nullptr; }
    if (m_fileMap) { CloseHandle(m_fileMap); m_fileMap = nullptr; }
    if (m_file) { CloseHandle(m_file); m_file = nullptr; }
}

// 映射整份词库，只建"记录起始偏移"索引，不复制任何字符串。
bool DictEngine::Load(const wchar_t* binPath) {
    HANDLE h = CreateFileW(binPath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE,
                           nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;

    LARGE_INTEGER size{};
    if (!GetFileSizeEx(h, &size) || size.QuadPart < 32) { CloseHandle(h); return false; }

    HANDLE map = CreateFileMappingW(h, nullptr, PAGE_READONLY, 0, 0, nullptr);
    if (!map) { CloseHandle(h); return false; }

    const unsigned char* base =
        static_cast<const unsigned char*>(MapViewOfFile(map, FILE_MAP_READ, 0, 0, 0));
    if (!base) { CloseHandle(map); CloseHandle(h); return false; }

    if (std::memcmp(base, "LDPY", 4) != 0) {
        UnmapViewOfFile(base); CloseHandle(map); CloseHandle(h);
        return false;
    }
    unsigned int version = 0, count = 0;
    std::memcpy(&version, base + 4, 4);
    std::memcpy(&count, base + 8, 4);
    if (count == 0 || count > 4000000) {
        UnmapViewOfFile(base); CloseHandle(map); CloseHandle(h);
        return false;
    }
    if (version == 2) {
        // 旧格式（头部没有分桶表）：扫一遍建索引，保证老词库还能用
        m_file = h; m_fileMap = map; m_base = base;
        m_size = static_cast<size_t>(size.QuadPart); m_count = count;
        unsigned int bucket[27];
        for (int i = 0; i < 27; ++i) bucket[i] = 0xFFFFFFFFu;
        size_t pos2 = 12;
        int lastL = -1;
        unsigned int seen = 0;
        while (pos2 + 2 <= m_size && seen < count) {
            const unsigned char* r = base + pos2;
            unsigned short wl = 0; std::memcpy(&wl, r, 2);
            size_t q = pos2 + 2 + (size_t)wl * 2;
            if (q >= m_size) break;
            unsigned char nl = base[q++]; 
            if (q + nl > m_size) break;
            const char fc = nl ? (char)base[q] : 0; q += nl;
            if (q >= m_size) break;
            unsigned char sl = base[q++]; q += sl;
            if (q >= m_size) break;
            unsigned char il = base[q++]; q += il; q += 8;
            if (q > m_size) break;
            int L = (fc >= 'a' && fc <= 'z') ? (fc - 'a') : -1;
            if (L != lastL) { if (L >= 0) bucket[L] = (unsigned int)pos2; lastL = L; }
            pos2 = q; ++seen;
        }
        unsigned int nxt = (unsigned int)pos2;
        for (int i = 25; i >= 0; --i) { if (bucket[i] == 0xFFFFFFFFu) bucket[i] = nxt; else nxt = bucket[i]; }
        bucket[26] = (unsigned int)pos2;
        std::memcpy(m_bucketStart, bucket, sizeof(m_bucketStart));
        // v2.9.2 不再建 bloom（旧的 C2 加成已删，省掉每次加载扫 90MB）
        return true;
    }
    if (version != 3) {
        UnmapViewOfFile(base); CloseHandle(map); CloseHandle(h);
        return false;
    }

    m_file = h;
    m_fileMap = map;
    m_base = base;
    m_size = static_cast<size_t>(size.QuadPart);
    m_count = count;

    // 头 = magic(4) + version(4) + count(4) + 27 个字节偏移(108) = 120
    if (m_size < 120) {
        UnmapViewOfFile(base); CloseHandle(map); CloseHandle(h);
        m_base = nullptr; return false;
    }
    std::memcpy(m_bucketStart, base + 12, sizeof(m_bucketStart));
    for (int i = 0; i < 27; ++i) {
        if (m_bucketStart[i] > m_size) { m_bucketStart[i] = static_cast<unsigned int>(m_size); }
    }
    // v2.9.2 不再建 bloom
    return true;
}

// 解析 pos 处的一条记录（零拷贝），next 返回下一条的起点
bool DictEngine::AtPos(size_t pos, View* out, size_t* next) const {
    if (!m_base || pos + 2 > m_size) return false;
    const unsigned char* p = m_base + pos;
    const unsigned char* end = m_base + m_size;

    unsigned short wlen = 0;
    std::memcpy(&wlen, p, 2);
    p += 2;
    if (p + (size_t)wlen * 2 > end) return false;
    out->word = reinterpret_cast<const wchar_t*>(p);
    out->wordLen = wlen;
    p += (size_t)wlen * 2;

    if (p + 1 > end) return false;
    unsigned char nlen = *p++;
    if (p + nlen > end) return false;
    out->nrm = std::string_view(reinterpret_cast<const char*>(p), nlen);
    p += nlen;

    if (p + 1 > end) return false;
    unsigned char slen = *p++;
    if (p + slen > end) return false;
    out->sylls = std::string_view(reinterpret_cast<const char*>(p), slen);
    p += slen;

    if (p + 1 > end) return false;
    unsigned char ilen = *p++;
    if (p + ilen > end) return false;
    out->initials = std::string_view(reinterpret_cast<const char*>(p), ilen);
    p += ilen;

    if (p + 8 > end) return false;
    std::memcpy(&out->weight, p, 8);
    p += 8;

    if (next) *next = static_cast<size_t>(p - m_base);
    return true;
}

// 按音节切分匹配。consumed 返回该候选吃掉几个字母。
double DictEngine::SyllableBonus(const View& v, std::string_view code, int* consumed) {
    if (consumed) *consumed = 0;
    const size_t n = code.size();
    if (v.sylls.empty() || n == 0) return -1e100;

    int totalSyll = 1;
    for (char c : v.sylls) if (c == ' ') ++totalSyll;

    size_t pos = 0;
    int syllIndex = 0;
    size_t cur = 0;
    while (cur <= v.sylls.size()) {
        size_t sp = v.sylls.find(' ', cur);
        std::string_view syl = (sp == std::string_view::npos)
                                   ? v.sylls.substr(cur)
                                   : v.sylls.substr(cur, sp - cur);
        if (!syl.empty()) {
            if (pos == n) {
                int extra = totalSyll - syllIndex;
                if (extra > 30) extra = 30;
                if (consumed) *consumed = static_cast<int>(n);
                return 1000.0 - extra * 2.0;
            }
            const size_t rem = n - pos;
            if (rem >= syl.size()) {
                if (code.compare(pos, syl.size(), syl) != 0) return -1e100;
                pos += syl.size();
            } else {
                if (syl.compare(0, rem, code, pos, rem) != 0) return -1e100;
                if (consumed) *consumed = static_cast<int>(n);
                return 900.0 - static_cast<double>(syl.size() - rem) * 10.0;
            }
            ++syllIndex;
        }
        if (sp == std::string_view::npos) break;
        cur = sp + 1;
    }

    if (pos == n) {
        if (consumed) *consumed = static_cast<int>(n);
        return 5000.0;
    }
    if (consumed) *consumed = static_cast<int>(pos);
    return 700.0 - static_cast<double>(n - pos) * 5.0;
}

static void InsertEnglishCand(std::vector<DictEngine::Cand>& ranked,
                              const std::unordered_set<std::string>& en,
                              const std::string& raw, const std::wstring& code);

std::vector<DictEngine::Cand> DictEngine::CandidatesEx(const std::wstring& code, int limit,
                                                       const std::wstring& prev) const {
    std::vector<Cand> empty;
    if (!Ready() || code.empty() || limit <= 0) return empty;
    const std::string raw = ToLowerAscii(code);
    if (raw.empty()) return empty;
    const std::string key = Norm(raw);

    if (key[0] < 'a' || key[0] > 'z') return empty;
    const int letterIdx = key[0] - 'a';
    size_t pos = m_bucketStart[letterIdx];
    const size_t endPos = m_bucketStart[letterIdx + 1];
    if (pos >= endPos) return empty;

    std::map<std::wstring, Cand> best;
    View v;
    while (pos < endPos) {
        size_t nxt = pos;
        if (!AtPos(pos, &v, &nxt) || nxt <= pos) break;
        pos = nxt;
        int consumed = 0;
        double bonus = SyllableBonus(v, raw, &consumed);

        if (bonus <= -1e90 && v.nrm.size() >= key.size() &&
            v.nrm.compare(0, key.size(), key) == 0) {
            int extra = static_cast<int>(v.nrm.size() - key.size());
            if (extra > 30) extra = 30;
            // v2.9.1 平/翘舌区分：音节逐字对上的才算整串精确（5000）；只靠归一化
            // （zh→z、sh→s、ang→an）对上的降到 4800。于是打 shi 时「是」(shi 精确)
            // 排在「四」(si 归一化才中) 前面，打 si 时反过来，不再混在一起。
            bonus = (v.nrm.size() == key.size()) ? 4800.0 : (400.0 - extra);
            consumed = static_cast<int>(raw.size());
        }
        if (bonus <= -1e90 && raw.size() >= 2 && v.initials.size() >= raw.size() &&
            v.initials.compare(0, raw.size(), raw) == 0) {
            bonus = (v.initials.size() == raw.size()) ? 800.0 : 150.0;
            consumed = static_cast<int>(raw.size());
        }
        if (bonus <= -1e90) continue;

        const std::wstring word(v.word, v.wordLen);
        // v2.9.2 上下文改用「自己的语料二元组」（ContextBoost，精确无误差），
        // 删掉旧的 bloom 判存加成：2^23 bit 对 185 万词实测误判率 41%，
        // 每按一键就有几十个候选白拿 +2000 档，表现为「连着打时首位变成不相干的词」。
        // 见 dict_engine.h 的 m_ctx / context_dict.txt。
        // 词典权重是原始计数（几十万），必须让档位优先于权重
        // v2.9.0：个人词库加成叠在权重上，上限 3e6 —— 小于档位内最小间隔 5e6，
        // 只重排同档候选，不会把「部分匹配」顶到「整句精确匹配」前面。
        const double score = bonus * 1e6 + v.weight + PersonalBoost(word) +
                             ContextBoost(prev, word);
        auto found = best.find(word);
        if (found == best.end()) {
            best.emplace(word, Cand{word, consumed, score});
        } else if (score > found->second.score) {
            found->second.score = score;
            found->second.consumed = consumed;
        }
    }

    std::vector<Cand> ranked;
    ranked.reserve(best.size());
    for (auto& kv : best) ranked.push_back(kv.second);

    // v2.9.0 个人词库：主词库没有的词（专有名词/新词）在这里补成候选。
    // 评分口径与主词库一致，权重给 1.6e6（高于腾讯词库的 1e6 底，低于常用词）。
    if (!m_personal.empty()) {
        for (const PWord& pw : m_personal) {
            if (pw.nrm.empty() || pw.nrm[0] != key[0]) continue;
            View pv;
            pv.word = pw.word.c_str();
            pv.wordLen = pw.word.size();
            pv.nrm = std::string_view(pw.nrm);
            pv.sylls = std::string_view(pw.sylls);
            pv.initials = std::string_view(pw.initials);
            pv.weight = 1.6e6;
            int consumed = 0;
            double bonus = SyllableBonus(pv, raw, &consumed);
            if (bonus <= -1e90 && pw.nrm.size() >= key.size() &&
                pw.nrm.compare(0, key.size(), key) == 0) {
                int extra = static_cast<int>(pw.nrm.size() - key.size());
                if (extra > 30) extra = 30;
                bonus = (pw.nrm.size() == key.size()) ? 5000.0 : (400.0 - extra);
                consumed = static_cast<int>(raw.size());
            }
            if (bonus <= -1e90) continue;
            const double ps = bonus * 1e6 + pv.weight + PersonalBoost(pw.word) +
                              ContextBoost(prev, pw.word);
            auto f = best.find(pw.word);
            if (f == best.end()) {
                best.emplace(pw.word, Cand{pw.word, consumed, ps});
            } else if (ps > f->second.score) {
                f->second.score = ps;
                f->second.consumed = consumed;
            }
        }
        ranked.clear();
        ranked.reserve(best.size());
        for (auto& kv : best) ranked.push_back(kv.second);
    }

    std::sort(ranked.begin(), ranked.end(), [](const Cand& a, const Cand& b) {
        if (a.score != b.score) return a.score > b.score;
        return a.word < b.word;
    });

    // C1 渐进提序（原版 _apply_progressive：记住的词每次选择前移 2 槽 × 次数）
    if (!m_rank.empty() || !m_global.empty()) {
        std::vector<Cand> moved = ranked;
        for (const Cand& c : ranked) {
            int lift = LiftLocked(raw, c.word);
            if (lift <= 0) continue;
            for (size_t i = 0; i < moved.size(); ++i) {
                if (moved[i].word == c.word) {
                    size_t target = (i > (size_t)lift) ? (i - (size_t)lift) : 0;
                    if (target < i) {
                        std::rotate(moved.begin() + (std::ptrdiff_t)target,
                                    moved.begin() + (std::ptrdiff_t)i,
                                    moved.begin() + (std::ptrdiff_t)i + 1);
                    }
                    break;
                }
            }
        }
        ranked.swap(moved);
    }
    InsertEnglishCand(ranked, m_english, raw, code);
    if (static_cast<int>(ranked.size()) > limit) ranked.resize(limit);
    return ranked;
}

// v2.8.1 中英混输：整串恰好是英文词 → 插入英文候选。
// 排位：放在「整串精确匹配的中文整词」(bonus=5000 档) 之后、其余中文候选之前，
// 这样 women→我们 这类既是拼音又是英文的词不会被英文抢首位；
// 而 hello/apple/book 这类非拼音串则英文直接居首。
static void InsertEnglishCand(std::vector<DictEngine::Cand>& ranked,
                              const std::unordered_set<std::string>& en,
                              const std::string& raw, const std::wstring& code) {
    if (en.empty() || !en.count(raw)) return;
    size_t ins = 0;
    while (ins < ranked.size() && ranked[ins].score >= 2.5e9 &&
           ranked[ins].consumed == static_cast<int>(raw.size())) ++ins;
    DictEngine::Cand ec{code, static_cast<int>(raw.size()), 0.0};
    ranked.insert(ranked.begin() + static_cast<std::ptrdiff_t>(ins), ec);
}

bool DictEngine::LoadEnglish(const wchar_t* path) {
    if (!path) return false;
    FILE* f = nullptr;
    if (_wfopen_s(&f, path, L"rb") != 0 || !f) return false;
    std::unordered_set<std::string> words;
    char line[256];
    while (fgets(line, sizeof(line), f)) {
        std::string w;
        for (char* p = line; *p; ++p) {
            unsigned char c = static_cast<unsigned char>(*p);
            if (c >= 'A' && c <= 'Z') w += static_cast<char>(c - 'A' + 'a');
            else if (c >= 'a' && c <= 'z') w += static_cast<char>(c);
            else break;   // 每行一词，遇空白/换行/其它字符即停
        }
        if (!w.empty()) words.insert(w);
    }
    fclose(f);
    m_english.swap(words);
    return !m_english.empty();
}

// ---- v2.9.0 个人词库 ----
// 文件格式（UTF-8，无 BOM 亦可）：word<TAB>pin yin<TAB>count，每行一条。
// 由 tools/build_personal.py 从使用记录生成；改完下次宿主 Activate 生效。
bool DictEngine::LoadPersonal(const wchar_t* path) {
    m_personal.clear();
    m_personalBoost.clear();
    if (!path) return false;
    FILE* f = nullptr;
    if (_wfopen_s(&f, path, L"rb") != 0 || !f) return false;
    std::string data;
    char buf[8192];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), f)) > 0) data.append(buf, n);
    fclose(f);
    if (data.size() >= 3 && (unsigned char)data[0] == 0xEF &&
        (unsigned char)data[1] == 0xBB && (unsigned char)data[2] == 0xBF)
        data.erase(0, 3);

    size_t pos = 0;
    while (pos < data.size()) {
        size_t eol = data.find('\n', pos);
        if (eol == std::string::npos) eol = data.size();
        std::string line = data.substr(pos, eol - pos);
        pos = eol + 1;
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty() || line[0] == '#') continue;

        size_t t1 = line.find('\t');
        if (t1 == std::string::npos) continue;
        size_t t2 = line.find('\t', t1 + 1);
        std::string w8 = line.substr(0, t1);
        // 两种行：word<TAB>count（只加权，词在主词库里）与
        //           word<TAB>pin yin<TAB>count（补词，主词库没有）
        const bool boostOnly = (t2 == std::string::npos);
        std::string py = boostOnly ? std::string() : line.substr(t1 + 1, t2 - t1 - 1);
        int cnt = 0;
        try {
            cnt = std::stoi(boostOnly ? line.substr(t1 + 1) : line.substr(t2 + 1));
        } catch (...) {
            cnt = 0;
        }
        if (w8.empty() || cnt <= 0) continue;

        int wl = MultiByteToWideChar(CP_UTF8, 0, w8.c_str(), (int)w8.size(), nullptr, 0);
        if (wl <= 0) continue;
        std::wstring word((size_t)wl, L'\0');
        MultiByteToWideChar(CP_UTF8, 0, w8.c_str(), (int)w8.size(), &word[0], wl);

        auto bit = m_personalBoost.find(word);
        if (bit == m_personalBoost.end()) m_personalBoost.emplace(word, cnt);
        else if (cnt > bit->second) bit->second = cnt;

        if (boostOnly || py.empty()) continue;

        // 拼音串 → 音节串 + 归一化整串 + 首字母
        std::string sylls, normFlat, initials;
        size_t p = 0;
        bool first = true;
        while (p < py.size()) {
            while (p < py.size() && (py[p] == ' ' || py[p] == '\t')) ++p;
            size_t q = p;
            while (q < py.size() && py[q] != ' ' && py[q] != '\t') ++q;
            if (q > p) {
                std::string tok = py.substr(p, q - p);
                for (char& c : tok) c = (char)tolower((unsigned char)c);
                if (!first) sylls.push_back(' ');
                sylls += tok;
                normFlat += tok;
                initials.push_back(tok[0]);
                first = false;
            }
            p = q;
        }
        if (sylls.empty()) continue;

        PWord pw;
        pw.word = word;
        pw.sylls = sylls;
        pw.nrm = Norm(normFlat);
        pw.initials = initials;
        pw.count = cnt;
        m_personal.push_back(std::move(pw));
    }
    return !m_personal.empty();
}

// 个人词库加权：次数越多越靠前，上限 20 次 × 150k = 3e6。
double DictEngine::PersonalBoost(const std::wstring& w) const {
    if (m_personalBoost.empty()) return 0.0;
    auto it = m_personalBoost.find(w);
    if (it == m_personalBoost.end()) return 0.0;
    int c = it->second;
    if (c > 20) c = 20;
    return static_cast<double>(c) * 150000.0;
}

// ---- v2.9.1 上下文二元组 ----
// 格式（UTF-8）：上一个词<TAB>候选词<TAB>次数。由 build_personal.py 从使用记录切词统计。
bool DictEngine::LoadContext(const wchar_t* path) {
    m_ctx.clear();
    if (!path) return false;
    FILE* f = nullptr;
    if (_wfopen_s(&f, path, L"rb") != 0 || !f) return false;
    std::string data;
    char buf[8192];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), f)) > 0) data.append(buf, n);
    fclose(f);
    if (data.size() >= 3 && (unsigned char)data[0] == 0xEF &&
        (unsigned char)data[1] == 0xBB && (unsigned char)data[2] == 0xBF)
        data.erase(0, 3);

    auto toW = [](const std::string& s, std::wstring* out) {
        int wl = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
        if (wl <= 0) return false;
        out->assign((size_t)wl, L'\0');
        MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &(*out)[0], wl);
        return true;
    };

    size_t pos = 0;
    while (pos < data.size()) {
        size_t eol = data.find('\n', pos);
        if (eol == std::string::npos) eol = data.size();
        std::string line = data.substr(pos, eol - pos);
        pos = eol + 1;
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty() || line[0] == '#') continue;
        size_t t1 = line.find('\t');
        if (t1 == std::string::npos) continue;
        size_t t2 = line.find('\t', t1 + 1);
        if (t2 == std::string::npos) continue;
        int cnt = 0;
        try { cnt = std::stoi(line.substr(t2 + 1)); } catch (...) { continue; }
        if (cnt <= 0) continue;
        std::wstring a, b;
        if (!toW(line.substr(0, t1), &a) || !toW(line.substr(t1 + 1, t2 - t1 - 1), &b)) continue;
        if (a.empty() || b.empty()) continue;
        m_ctx[a].emplace_back(std::move(b), cnt);
    }
    return !m_ctx.empty();
}

// 上下文加成：上限 15 次 × 100k = 1.5e6。
// 与个人加权（上限 3e6）合计 4.5e6，仍小于档位内最小间隔 5e6。
double DictEngine::ContextBoost(const std::wstring& prev, const std::wstring& w) const {
    if (prev.empty() || m_ctx.empty()) return 0.0;
    auto it = m_ctx.find(prev);
    if (it == m_ctx.end()) return 0.0;
    for (const auto& kv : it->second) {
        if (kv.first == w) {
            int c = kv.second > 15 ? 15 : kv.second;
            return static_cast<double>(c) * 100000.0;
        }
    }
    return 0.0;
}

std::vector<std::wstring> DictEngine::Candidates(const std::wstring& code, int limit) const {
    std::vector<std::wstring> out;
    for (const Cand& c : CandidatesEx(code, limit)) out.push_back(c.word);
    return out;
}

// ==========================================================================
// 2.7.3 C1/C2：词频学习 + 上下文加成（原版 pinyin_engine.py 功能补全）
// ==========================================================================
static uint64_t BloomHash(const wchar_t* w, size_t n, uint64_t seed) {
    uint64_t h = 0xcbf29ce484222325ULL ^ seed;
    for (size_t i = 0; i < n; ++i) {
        h ^= static_cast<uint64_t>(w[i]);
        h *= 0x100000001b3ULL;
    }
    return h;
}

void DictEngine::BuildBloomAsync() {
    bool expected = false;
    if (!m_bloomBuilt.compare_exchange_strong(expected, true)) return;
    std::thread([this]() {
        // 后台扫一遍词表建 bloom（2^23 bits ≈ 1MB，1.85M 词 k=5 误判率 ≈1%）。
        // 首次会读满 90MB 页缓存（OS 共享），后续进程直接命中页缓存。
        std::vector<unsigned long long> bits((size_t)1 << 20, 0);   // 2^26 bit = 8MB
        const size_t NB = bits.size() * 64;
        View v;
        size_t pos = m_bucketStart[0];
        const size_t endPos = m_bucketStart[26];
        while (pos < endPos && endPos <= m_size) {
            size_t nxt = pos;
            if (!AtPos(pos, &v, &nxt) || nxt <= pos) break;
            pos = nxt;
            const uint64_t base = BloomHash(v.word, v.wordLen, 0);
            for (int k = 0; k < 5; ++k) {
                uint64_t idx = (base + (uint64_t)k * 0x9E3779B97F4A7C15ULL) % NB;
                bits[idx >> 6] |= (1ULL << (idx & 63));
            }
        }
        {
            std::lock_guard<std::mutex> lk(m_bloomLock);
            m_bloom = std::move(bits);
        }
        m_bloomReady.store(true);
    }).detach();   // 线程必须 detach：引擎是进程级单例，绝不能留 joinable 线程
}

bool DictEngine::WordExists(const std::wstring& word) const {
    if (word.empty() || !m_bloomReady.load()) return false;
    std::lock_guard<std::mutex> lk(m_bloomLock);
    const size_t NB = m_bloom.size() * 64;
    if (NB == 0) return false;
    const uint64_t base = BloomHash(word.c_str(), word.size(), 0);
    for (int k = 0; k < 5; ++k) {
        uint64_t idx = (base + (uint64_t)k * 0x9E3779B97F4A7C15ULL) % NB;
        if (!(m_bloom[idx >> 6] & (1ULL << (idx & 63)))) return false;
    }
    return true;
}

int DictEngine::LiftLocked(const std::string& rawCode, const std::wstring& word) const {
    int count = 0;
    auto rc = m_rank.find(rawCode);
    if (rc != m_rank.end()) {
        auto wc = rc->second.find(word);
        if (wc != rc->second.end()) count = wc->second;
    }
    if (count <= 0) {
        // 旧格式/无编码场景：整词计数，最多按 3 次算（原版 LEGACY_MAX_LIFT）
        auto gc = m_global.find(word);
        if (gc != m_global.end()) count = gc->second > 3 ? 3 : gc->second;
    }
    if (count <= 0) return 0;
    return 2 * count;   // SLOTS_PER_SELECTION = 2
}

static void JsonEscapeInto(std::string& out, const std::wstring& s) {
    int need = WideCharToMultiByte(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0, nullptr, nullptr);
    std::string utf8(need > 0 ? (size_t)need : 0, '\0');
    if (need > 0)
        WideCharToMultiByte(CP_UTF8, 0, s.c_str(), (int)s.size(), &utf8[0], need, nullptr, nullptr);
    static const char* HEXD = "0123456789abcdef";
    for (unsigned char c : utf8) {
        if (c == '"' || c == '\\') { out.push_back('\\'); out.push_back((char)c); }
        else if (c < 0x20) { out += "\\u00"; out.push_back(HEXD[(c >> 4) & 15]); out.push_back(HEXD[c & 15]); }
        else out.push_back((char)c);
    }
}

void DictEngine::SaveUserFreqLocked() {
    if (m_freqPath.empty()) return;
    std::string out = "{\"ver\":2,\"code\":{";
    bool firstCode = true;
    for (auto& ck : m_rank) {
        if (ck.second.empty()) continue;
        if (!firstCode) out += ",";
        firstCode = false;
        out += "\"";
        JsonEscapeInto(out, std::wstring(ck.first.begin(), ck.first.end()));
        out += "\":{";
        bool firstW = true;
        for (auto& wv : ck.second) {
            if (!firstW) out += ",";
            firstW = false;
            out += "\"";
            JsonEscapeInto(out, wv.first);
            out += "\":";
            out += std::to_string(wv.second);
        }
        out += "}";
    }
    out += "},\"global\":{";
    bool firstG = true;
    for (auto& gv : m_global) {
        if (!firstG) out += ",";
        firstG = false;
        out += "\"";
        JsonEscapeInto(out, gv.first);
        out += "\":";
        out += std::to_string(gv.second);
    }
    out += "}}";
    std::wstring tmp = m_freqPath + L".tmp";
    HANDLE h = CreateFileW(tmp.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    DWORD w = 0;
    WriteFile(h, out.data(), (DWORD)out.size(), &w, nullptr);
    CloseHandle(h);
    MoveFileExW(tmp.c_str(), m_freqPath.c_str(), MOVEFILE_REPLACE_EXISTING);
}

void DictEngine::Remember(const std::wstring& word, const std::wstring& code) {
    if (word.empty()) return;
    std::lock_guard<std::mutex> lk(m_freqLock);
    ++m_global[word];
    if (!code.empty()) {
        std::string key = ToLowerAscii(code);
        ++m_rank[key][word];
    }
    SaveUserFreqLocked();   // 文件只有几 KB，选择操作低频，即写防丢
}

// 极简 JSON 解析：只认本引擎自己写出的 {"ver":N,"code":{"py":{"词":n}},"global":{"词":n}}
// 形状。防御式（无异常、全边界检查），任何异常形状立即放弃整份文件。
namespace {
struct MiniJson {
    const std::string& s;
    size_t p = 0;
    bool bad = false;
    explicit MiniJson(const std::string& str) : s(str) {}
    void Ws() { while (p < s.size() && (s[p] == ' ' || s[p] == '\t' || s[p] == (char)13 || s[p] == '\n')) ++p; }
    bool Peek(char c) { Ws(); return p < s.size() && s[p] == c; }
    bool Lit(char c) { Ws(); if (p >= s.size() || s[p] != c) { bad = true; return false; } ++p; return true; }
    bool Str(std::wstring& out) {
        Ws();
        if (p >= s.size() || s[p] != '"') { bad = true; return false; }
        ++p;
        out.clear();
        while (p < s.size()) {
            unsigned char c = (unsigned char)s[p];
            if (c == '"') { ++p; return true; }
            if (c == '\\') {
                ++p;
                if (p >= s.size()) break;
                char e = s[p];
                if (e == 'u') {
                    if (p + 4 >= s.size()) break;
                    unsigned v = 0;
                    for (int i = 1; i <= 4; ++i) {
                        char h = s[p + (size_t)i];
                        v = v * 16 + (unsigned)(h >= '0' && h <= '9' ? h - '0'
                                       : h >= 'a' && h <= 'f' ? h - 'a' + 10
                                       : h >= 'A' && h <= 'F' ? h - 'A' + 10 : 0xF);
                    }
                    out.push_back((wchar_t)v);
                    p += 5;
                } else {
                    out.push_back(e == 'n' ? L'\n' : e == 't' ? L'\t' : e == 'r' ? (wchar_t)13 : (wchar_t)e);
                    ++p;
                }
            } else {
                // UTF-8 多字节 → 宽字符
                int len = (c >= 0xF0) ? 4 : (c >= 0xE0) ? 3 : (c >= 0xC0) ? 2 : 1;
                if (len == 1) { out.push_back((wchar_t)c); ++p; continue; }
                if (p + (size_t)len > s.size()) break;
                unsigned cp = 0;
                for (int i = 0; i < len; ++i) {
                    unsigned char b = (unsigned char)s[p + (size_t)i];
                    if (i == 0) cp = b & (len == 4 ? 0x07 : len == 3 ? 0x0F : 0x1F);
                    else cp = (cp << 6) | (b & 0x3F);
                }
                out.push_back((wchar_t)cp);
                p += (size_t)len;
            }
        }
        bad = true;
        return false;
    }
    bool Num(int& out) {
        Ws();
        size_t q = p;
        while (q < s.size() && s[q] >= '0' && s[q] <= '9') ++q;
        if (q == p) { bad = true; return false; }
        if (q - p > 9) { bad = true; return false; }   // 超 INT_MAX 会使 stoi 抛 out_of_range（守约：不抛异常）
        out = std::stoi(s.substr(p, q - p));
        p = q;
        return true;
    }
};
} // namespace

bool DictEngine::LoadUserFreq(const std::wstring& path) {
    std::lock_guard<std::mutex> lk(m_freqLock);
    m_freqPath = path;
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;
    std::string s;
    {
        char buf[262144];   // 256KB 上限：几千个记忆词绰绰有余，超出按截断前的完整条目解析
        DWORD got = 0;
        ReadFile(h, buf, sizeof(buf) - 1, &got, nullptr);
        CloseHandle(h);
        if (!got) return false;
        s.assign(buf, got);
    }
    MiniJson js(s);
    // {"ver":2,"code":{...},"global":{...}}
    std::map<std::string, std::map<std::wstring, int>> rank;
    std::map<std::wstring, int> globalMem;
    if (!js.Lit('{')) return false;
    std::wstring top;
    bool sawCode = false, sawGlobal = false;
    while (!js.bad) {
        js.Ws();
        if (js.Peek('}')) { js.Lit('}'); break; }
        if (!js.Str(top)) break;
        if (!js.Lit(':')) break;
        if (top == L"ver") {
            int v = 0;
            if (!js.Num(v)) break;
        } else if (top == L"code") {
            sawCode = true;
            if (!js.Lit('{')) break;
            if (js.Peek('}')) { js.Lit('}'); } else {  // 非空对象
                for (;;) {
                    std::wstring codeKey;
                    if (!js.Str(codeKey)) { js.bad = true; break; }
                    if (!js.Lit(':')) break;
                    if (!js.Lit('{')) break;
                    std::map<std::wstring, int> bucket;
                    for (;;) {
                        std::wstring w;
                        if (!js.Str(w)) { js.bad = true; break; }
                        if (!js.Lit(':')) break;
                        int n = 0;
                        if (!js.Num(n)) break;
                        if (n > 0 && w.size() <= 16) bucket[w] = n;
                        js.Ws();
                        if (js.Peek('}')) { js.Lit('}'); break; }
                        if (!js.Lit(',')) break;
                    }
                    std::string ck(codeKey.begin(), codeKey.end());
                    if (!bucket.empty()) rank[ck] = bucket;
                    js.Ws();
                    if (js.bad || js.Peek('}')) { js.Lit('}'); break; }
                    if (!js.Lit(',')) break;
                }
            }
        } else if (top == L"global") {
            sawGlobal = true;
            if (!js.Lit('{')) break;
            if (js.Peek('}')) { js.Lit('}'); } else {
                for (;;) {
                    std::wstring w;
                    if (!js.Str(w)) { js.bad = true; break; }
                    if (!js.Lit(':')) break;
                    int n = 0;
                    if (!js.Num(n)) break;
                    if (n > 0 && w.size() <= 16) globalMem[w] = n;
                    js.Ws();
                    if (js.Peek('}')) { js.Lit('}'); break; }
                    if (!js.Lit(',')) break;
                }
            }
        } else {
            js.bad = true;
            break;
        }
        js.Ws();
        if (js.bad || js.Peek('}')) { js.Lit('}'); break; }
        if (!js.Lit(',')) break;
    }
    if (js.bad) return false;
    if (!sawCode && !sawGlobal) return false;
    m_rank.swap(rank);
    m_global.swap(globalMem);
    return true;
}
