#pragma once
#include <atomic>
#include <map>
#include <mutex>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

// 词库引擎（v2 索引：词 + 整串拼音 + 音节序列 + 首字母 + 权重）
//
// 关键设计：**mmap 映射整份词库，不逐条建对象**。
// 1.85M 条词如果按 std::wstring/std::string 建对象，每个进程要吃 300MB；
// 映射后只有一份页缓存被所有进程共享，私有内存只剩一个几 MB 的偏移数组。
class DictEngine {
public:
    static DictEngine& Instance();

    bool Load(const wchar_t* binPath);
    bool Ready() const { return m_base != nullptr && m_count > 0; }
    size_t EntryCount() const { return m_count; }

    std::vector<std::wstring> Candidates(const std::wstring& code, int limit = 9) const;

    // 带"消费了几个字母"的候选：选中后剩余拼音可以继续组字
    struct Cand {
        std::wstring word;
        int consumed;
        double score;
    };
    std::vector<Cand> CandidatesEx(const std::wstring& code, int limit = 9,
                                    const std::wstring& prev = L"") const;

    // ------------------------------------------------------------------
    // 2.7.3 接线（原版 pinyin_engine.py 功能补全）
    // ------------------------------------------------------------------
    // C1 词频学习/渐进提序：选中即记（word+code），每次选择前移 2 槽；
    //     整词计数兜底（旧格式最多按 3 次）。持久化 user_freq.json。
    void Remember(const std::wstring& word, const std::wstring& code);
    bool LoadUserFreq(const std::wstring& path);
    // v2.8.1 中英混输：加载英文词表（每行一词，小写），整串精确匹配时给出英文候选
    bool LoadEnglish(const wchar_t* path);
    // v2.9.0 个人词库：word<TAB>拼音(空格分隔)<TAB>次数。
    // 同时给主词库里已有的词加权（"常用的调到前面"），主词库没有的词直接补成候选
    // （如「灵动输入法」这类专有名词）。
    bool LoadPersonal(const wchar_t* path);
    // v2.9.1 上下文二元组：prev<TAB>next<TAB>count。用用户自己的语料统计
    // 「上一个词之后打什么」，给候选加成 —— 轻量语境判断，按键时零成本。
    bool LoadContext(const wchar_t* path);
    // C2 上下文组合加成：prev+word 自身成词则 +2000（bloom 判存，1% 误判只影响排序）
    bool WordExists(const std::wstring& word) const;

private:
    DictEngine() = default;
    ~DictEngine();
    DictEngine(const DictEngine&) = delete;
    DictEngine& operator=(const DictEngine&) = delete;

    struct View {
        const wchar_t* word = nullptr;
        size_t wordLen = 0;
        std::string_view nrm;
        std::string_view sylls;
        std::string_view initials;
        double weight = 0.0;
    };
    bool AtPos(size_t pos, View* out, size_t* next) const;
    static double SyllableBonus(const View& v, std::string_view code, int* consumed);

    static std::string Norm(const std::string& s);
    static std::string ToLowerAscii(std::wstring s);

    // 2.7.3 C1 词频学习 / C2 上下文加成 状态
    std::map<std::string, std::map<std::wstring, int>> m_rank;  // code -> word -> 次数
    std::map<std::wstring, int> m_global;                       // 整词次数（兜底，最多按 3 次提序）
    std::unordered_set<std::string> m_english;                  // v2.8.1 英文词表（小写整词）
    // v2.9.0 个人词库：主词库之外的用户词 + 给主词库词加权用的计数
    struct PWord {
        std::wstring word;
        std::string sylls;      // "ling dong shu ru fa"
        std::string nrm;        // Norm 归一化后的整串
        std::string initials;   // "ldsrf"
        int count = 0;
    };
    std::vector<PWord> m_personal;
    std::unordered_map<std::wstring, int> m_personalBoost;      // 任意词 -> 次数
    double PersonalBoost(const std::wstring& w) const;
    // v2.9.1 上下文：上一个词 -> [(下一个词, 次数)]
    std::unordered_map<std::wstring, std::vector<std::pair<std::wstring, int>>> m_ctx;
    double ContextBoost(const std::wstring& prev, const std::wstring& w) const;
    std::wstring m_freqPath;
    mutable std::mutex m_freqLock;
    mutable std::mutex m_bloomLock;
    std::vector<unsigned long long> m_bloom;    // 词表 bloom（2^23 bits ≈ 1MB）
    std::atomic<bool> m_bloomReady{false};
    std::atomic<bool> m_bloomBuilt{false};
    void BuildBloomAsync();
    void SaveUserFreqLocked();
    int LiftLocked(const std::string& rawCode, const std::wstring& word) const;

    void* m_file = nullptr;
    void* m_fileMap = nullptr;
    const unsigned char* m_base = nullptr;
    size_t m_size = 0;

    // 文件头里直接带 26 个首字母的字节偏移（v3），加载时只读 108 字节，
    // 不必扫全表 —— 扫全表会把整份 90MB 词库读进内存。
    unsigned int m_bucketStart[27] = {};
    unsigned int m_count = 0;
};
