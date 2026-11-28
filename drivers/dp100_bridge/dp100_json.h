// dp100_json.h - strict, self-contained RFC 8259 JSON object parser and serializer.
//
// Why this exists: ``ir_dp100_bridge.dll`` is compiled against an installed IR SDK prefix only
// (see ``build_dp100_bridge.ps1``), so it must not reach into the SDK source tree or into
// ``third_party/nlohmann_json``.  The bridge validates one flat config object
// (``dll_path`` / ``serial`` / ``timeout_ms``), therefore this header implements exactly what
// that contract needs and nothing else:
//
//   * strict RFC 8259 grammar - no comments, no trailing commas, no ``NaN``/``Infinity``
//     literals, no single quotes, no unquoted keys;
//   * the complete JSON escape set including ``\uXXXX`` with UTF-16 surrogate pairs decoded to
//     UTF-8.  Lone/mismatched surrogates, truncated escapes, unknown escapes and unescaped
//     control characters (< 0x20) are rejected.  ``\u0000`` decodes to a real NUL byte inside
//     the ``std::string`` so the caller can reject it explicitly instead of silently truncating;
//   * raw bytes >= 0x80 inside strings must be well-formed UTF-8: overlong encodings, stray
//     continuation bytes, UTF-8-encoded surrogate halves, values > U+10FFFF and truncated
//     sequences are rejected instead of being copied through;
//   * number lexemes are kept verbatim *and* parsed exactly, so a caller can demand a true
//     integer literal (``1500``) and reject floats (``1500.5``), leading zeros (``01500``)
//     and out-of-int64 ranges instead of relying on lossy ``double`` conversion.  The exact
//     int64_t range (including ``INT64_MIN``) is accepted via uint64_t accumulation;
//   * duplicate object keys and trailing non-whitespace tokens are hard errors;
//   * arrays, nested objects, booleans and ``null`` parse cleanly but stay opaque values, with a
//     recursion depth cap (``kMaxDepth``) so a hostile config cannot exhaust the stack;
//   * a minimal object builder plus a string escaper so probes/tests can emit config JSON
//     without a third-party serializer.
//
// Standard library only (<cstdint> / <string> / <string_view> / <utility> / <vector>).
#pragma once

#include <cstdint>
#include <new>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace dp100_json {

// Maximum nesting accepted/re-emitted for arrays and objects (root object = depth 1).
constexpr int kMaxDepth = 64;

// Bounds of the exact int64_t range used by strict integer validation.
constexpr uint64_t kInt64MaxMagnitude = 9223372036854775807ULL;  // INT64_MAX
constexpr uint64_t kInt64MinMagnitude = 9223372036854775808ULL;  // |INT64_MIN|

enum class Type {
    Null,
    Bool,
    Number,
    String,
    Array,
    Object,
};

// Defined after ``Value``; declared here because ``Value::dump()`` reuses it.
inline std::string quote(std::string_view text);

// A parsed JSON value.  Object members keep document order so callers can report the first
// unsupported key deterministically.
class Value
{
public:
    using Member = std::pair<std::string, Value>;
    using MemberList = std::vector<Member>;

    Type type = Type::Null;
    bool bool_value = false;
    // String: decoded UTF-8 bytes (may contain an embedded NUL from ``\u0000``).
    // Number: the verbatim RFC 8259 lexeme.
    std::string text;
    bool integer_literal = false;   // number written without '.'/'e'/'E'
    bool integral_value = false;    // ...and its magnitude fits int64_t
    int64_t int_value = 0;
    std::vector<Value> items;       // Array elements
    MemberList members;             // Object members (document order, unique keys)

    bool isNull() const noexcept { return type == Type::Null; }
    bool isBool() const noexcept { return type == Type::Bool; }
    bool isNumber() const noexcept { return type == Type::Number; }
    bool isString() const noexcept { return type == Type::String; }
    bool isArray() const noexcept { return type == Type::Array; }
    bool isObject() const noexcept { return type == Type::Object; }

    // True only for a number written as an integer literal whose value fits int64_t.
    bool isInteger() const noexcept
    {
        return type == Type::Number && integer_literal && integral_value;
    }

    // First member named ``key`` or nullptr.  Duplicate keys never reach a parsed document.
    const Value *find(std::string_view key) const noexcept
    {
        for (const Member &member : members) {
            if (member.first == key) return &member.second;
        }
        return nullptr;
    }

    // Re-serialize this value (deterministic, compact, no trailing whitespace).
    std::string dump() const
    {
        std::string out;
        dumpInto(out, 1);
        return out;
    }

private:
    void dumpInto(std::string &out, int depth) const
    {
        if (depth > kMaxDepth) {
            throw std::runtime_error("dp100_json: value nesting exceeds kMaxDepth");
        }
        switch (type) {
        case Type::Null:
            out += "null";
            return;
        case Type::Bool:
            out += bool_value ? "true" : "false";
            return;
        case Type::Number:
            out += text;
            return;
        case Type::String:
            out += quote(text);
            return;
        case Type::Array: {
            out += '[';
            bool first = true;
            for (const Value &item : items) {
                if (!first) out += ',';
                first = false;
                item.dumpInto(out, depth + 1);
            }
            out += ']';
            return;
        }
        case Type::Object: {
            out += '{';
            bool first = true;
            for (const Member &member : members) {
                if (!first) out += ',';
                first = false;
                out += quote(member.first);
                out += ':';
                member.second.dumpInto(out, depth + 1);
            }
            out += '}';
            return;
        }
        }
        out += "null";
    }
};

// --------------------------------------------------------------------------- string escaping
inline char hexDigitChar(unsigned value) noexcept
{
    return static_cast<char>(value < 10 ? ('0' + value) : ('a' + (value - 10)));
}

// Append ``code_point`` as UTF-8.  Returns false for surrogates / out-of-range values.
inline bool appendUtf8(std::string &out, uint32_t code_point)
{
    if (code_point <= 0x7Fu) {
        out.push_back(static_cast<char>(code_point));
        return true;
    }
    if (code_point <= 0x7FFu) {
        out.push_back(static_cast<char>(0xC0u | (code_point >> 6)));
        out.push_back(static_cast<char>(0x80u | (code_point & 0x3Fu)));
        return true;
    }
    if (code_point >= 0xD800u && code_point <= 0xDFFFu) return false; // surrogate half
    if (code_point <= 0xFFFFu) {
        out.push_back(static_cast<char>(0xE0u | (code_point >> 12)));
        out.push_back(static_cast<char>(0x80u | ((code_point >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (code_point & 0x3Fu)));
        return true;
    }
    if (code_point <= 0x10FFFFu) {
        out.push_back(static_cast<char>(0xF0u | (code_point >> 18)));
        out.push_back(static_cast<char>(0x80u | ((code_point >> 12) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | ((code_point >> 6) & 0x3Fu)));
        out.push_back(static_cast<char>(0x80u | (code_point & 0x3Fu)));
        return true;
    }
    return false;
}

// Serialize ``text`` as a JSON string literal (quotes included).
inline std::string quote(std::string_view text)
{
    std::string out;
    out.reserve(text.size() + 2);
    out.push_back('"');
    for (const char raw : text) {
        const unsigned char ch = static_cast<unsigned char>(raw);
        switch (ch) {
        case '"': out += "\\\""; break;
        case '\\': out += "\\\\"; break;
        case '\b': out += "\\b"; break;
        case '\f': out += "\\f"; break;
        case '\n': out += "\\n"; break;
        case '\r': out += "\\r"; break;
        case '\t': out += "\\t"; break;
        default:
            if (ch < 0x20u) {
                out += "\\u00";
                out.push_back(hexDigitChar((ch >> 4) & 0x0Fu));
                out.push_back(hexDigitChar(ch & 0x0Fu));
            } else {
                out.push_back(static_cast<char>(ch));
            }
            break;
        }
    }
    out.push_back('"');
    return out;
}

// --------------------------------------------------------------------------- parser
namespace detail {

inline bool isDigit(char ch) noexcept { return ch >= '0' && ch <= '9'; }
inline bool isDigit1to9(char ch) noexcept { return ch >= '1' && ch <= '9'; }

inline int hexValue(char ch) noexcept
{
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
    if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
    return -1;
}

class Parser
{
public:
    explicit Parser(std::string_view text) noexcept : text_(text) {}

    bool parseDocument(Value &out, std::string &error)
    {
        skipSpace();
        if (pos_ >= text_.size()) {
            error = makeError("JSON input is empty");
            return false;
        }
        if (!parseValue(out, 0)) {
            error = error_;
            return false;
        }
        skipSpace();
        if (pos_ != text_.size()) {
            error = makeError("unexpected trailing characters after the JSON value");
            return false;
        }
        return true;
    }

private:
    std::string makeError(std::string_view message) const
    {
        return "invalid JSON at offset " + std::to_string(pos_) + ": " + std::string(message);
    }

    bool fail(std::string_view message)
    {
        if (error_.empty()) error_ = makeError(message);
        return false;
    }

    void skipSpace() noexcept
    {
        while (pos_ < text_.size()) {
            const char ch = text_[pos_];
            if (ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r') {
                ++pos_;
                continue;
            }
            break;
        }
    }

    bool parseValue(Value &out, int depth)
    {
        if (depth > kMaxDepth) return fail("nesting exceeds kMaxDepth");
        skipSpace();
        if (pos_ >= text_.size()) return fail("unexpected end of JSON input");
        const char ch = text_[pos_];
        switch (ch) {
        case '{':
            return parseObject(out, depth);
        case '[':
            return parseArray(out, depth);
        case '"':
            out = Value{};
            out.type = Type::String;
            return parseString(out.text);
        case 't':
            return parseLiteral("true", out, true);
        case 'f':
            return parseLiteral("false", out, false);
        case 'n':
            return parseNullLiteral(out);
        default:
            if (ch == '-' || isDigit(ch)) return parseNumber(out);
            return fail("unexpected character at value position");
        }
    }

    bool parseLiteral(std::string_view literal, Value &out, bool value)
    {
        if (text_.compare(pos_, literal.size(), literal) != 0) {
            return fail("invalid literal (expected true/false/null)");
        }
        pos_ += literal.size();
        out = Value{};
        out.type = Type::Bool;
        out.bool_value = value;
        return true;
    }

    bool parseNullLiteral(Value &out)
    {
        if (text_.compare(pos_, 4, std::string_view("null")) != 0) {
            return fail("invalid literal (expected true/false/null)");
        }
        pos_ += 4;
        out = Value{};
        out.type = Type::Null;
        return true;
    }

    bool parseObject(Value &out, int depth)
    {
        out = Value{};
        out.type = Type::Object;
        ++pos_; // '{'
        skipSpace();
        if (pos_ < text_.size() && text_[pos_] == '}') {
            ++pos_;
            return true;
        }
        while (true) {
            skipSpace();
            if (pos_ >= text_.size()) return fail("unterminated object");
            if (text_[pos_] != '"') return fail("object key must be a double-quoted string");
            std::string key;
            if (!parseString(key)) return false;
            for (const Value::Member &member : out.members) {
                if (member.first == key) return fail("duplicate object key");
            }
            skipSpace();
            if (pos_ >= text_.size() || text_[pos_] != ':') {
                return fail("expected ':' after object key");
            }
            ++pos_;
            Value value;
            if (!parseValue(value, depth + 1)) return false;
            out.members.emplace_back(std::move(key), std::move(value));
            skipSpace();
            if (pos_ >= text_.size()) return fail("unterminated object");
            const char ch = text_[pos_];
            if (ch == ',') {
                ++pos_;
                continue;
            }
            if (ch == '}') {
                ++pos_;
                return true;
            }
            return fail("expected ',' or '}' inside object");
        }
    }

    bool parseArray(Value &out, int depth)
    {
        out = Value{};
        out.type = Type::Array;
        ++pos_; // '['
        skipSpace();
        if (pos_ < text_.size() && text_[pos_] == ']') {
            ++pos_;
            return true;
        }
        while (true) {
            Value item;
            if (!parseValue(item, depth + 1)) return false;
            out.items.push_back(std::move(item));
            skipSpace();
            if (pos_ >= text_.size()) return fail("unterminated array");
            const char ch = text_[pos_];
            if (ch == ',') {
                ++pos_;
                continue;
            }
            if (ch == ']') {
                ++pos_;
                return true;
            }
            return fail("expected ',' or ']' inside array");
        }
    }

    // Number of bytes in the well-formed UTF-8 sequence starting at ``pos_``, or 0 when the
    // bytes there are not a valid sequence (overlong, surrogate, stray continuation, truncated
    // or out-of-range > U+10FFFF).
    size_t utf8SequenceLength() const noexcept
    {
        const size_t available = text_.size() - pos_;
        const unsigned char lead = static_cast<unsigned char>(text_[pos_]);
        const auto byte_at = [&](size_t index) -> unsigned char {
            return static_cast<unsigned char>(text_[pos_ + index]);
        };
        const auto continuation = [&](size_t index) -> bool {
            return index < available && (byte_at(index) & 0xC0u) == 0x80u;
        };
        const auto in_range = [&](size_t index, unsigned char low, unsigned char high) -> bool {
            return index < available && byte_at(index) >= low && byte_at(index) <= high;
        };

        if (lead >= 0xC2u && lead <= 0xDFu) {          // 2-byte: C2..DF 80..BF
            return continuation(1) ? 2u : 0u;
        }
        if (lead == 0xE0u) {                           // 3-byte, no overlong: E0 A0..BF 80..BF
            return (in_range(1, 0xA0u, 0xBFu) && continuation(2)) ? 3u : 0u;
        }
        if (lead >= 0xE1u && lead <= 0xECu) {          // 3-byte: E1..EC 80..BF 80..BF
            return (continuation(1) && continuation(2)) ? 3u : 0u;
        }
        if (lead == 0xEDu) {                           // 3-byte, reject surrogates: ED 80..9F 80..BF
            return (in_range(1, 0x80u, 0x9Fu) && continuation(2)) ? 3u : 0u;
        }
        if (lead >= 0xEEu && lead <= 0xEFu) {          // 3-byte: EE..EF 80..BF 80..BF
            return (continuation(1) && continuation(2)) ? 3u : 0u;
        }
        if (lead == 0xF0u) {                           // 4-byte, no overlong: F0 90..BF 80..BF 80..BF
            return (in_range(1, 0x90u, 0xBFu) && continuation(2) && continuation(3)) ? 4u : 0u;
        }
        if (lead >= 0xF1u && lead <= 0xF3u) {          // 4-byte: F1..F3 80..BF 80..BF 80..BF
            return (continuation(1) && continuation(2) && continuation(3)) ? 4u : 0u;
        }
        if (lead == 0xF4u) {                           // 4-byte, <= U+10FFFF: F4 80..8F 80..BF 80..BF
            return (in_range(1, 0x80u, 0x8Fu) && continuation(2) && continuation(3)) ? 4u : 0u;
        }
        // 0x80..0xBF (stray continuation), 0xC0..0xC1 (overlong lead) and 0xF5..0xFF are invalid.
        return 0u;
    }

    bool readHex4(uint32_t &out)
    {
        if (pos_ + 4 > text_.size()) return fail("truncated \\u escape");
        uint32_t value = 0;
        for (int i = 0; i < 4; ++i) {
            const int digit = hexValue(text_[pos_ + static_cast<size_t>(i)]);
            if (digit < 0) return fail("invalid hex digit in \\u escape");
            value = (value << 4) | static_cast<uint32_t>(digit);
        }
        pos_ += 4;
        out = value;
        return true;
    }

    bool parseString(std::string &out)
    {
        // text_[pos_] == '"'
        ++pos_;
        out.clear();
        while (true) {
            if (pos_ >= text_.size()) return fail("unterminated string");
            const unsigned char ch = static_cast<unsigned char>(text_[pos_]);
            if (ch == '"') {
                ++pos_;
                return true;
            }
            if (ch < 0x20u) return fail("unescaped control character inside string");
            if (ch >= 0x80u) {
                // Raw non-ASCII bytes must be a well-formed UTF-8 sequence: overlong forms,
                // stray continuation bytes, UTF-8-encoded surrogates, > U+10FFFF values and
                // truncated sequences are all rejected instead of being copied blindly.
                const size_t length = utf8SequenceLength();
                if (length == 0) return fail("invalid UTF-8 byte sequence inside string");
                out.append(text_.data() + pos_, length);
                pos_ += length;
                continue;
            }
            if (ch != '\\') {
                out.push_back(static_cast<char>(ch));
                ++pos_;
                continue;
            }
            ++pos_; // consume '\'
            if (pos_ >= text_.size()) return fail("unterminated escape sequence");
            const char escape = text_[pos_++];
            switch (escape) {
            case '"': out.push_back('"'); break;
            case '\\': out.push_back('\\'); break;
            case '/': out.push_back('/'); break;
            case 'b': out.push_back('\b'); break;
            case 'f': out.push_back('\f'); break;
            case 'n': out.push_back('\n'); break;
            case 'r': out.push_back('\r'); break;
            case 't': out.push_back('\t'); break;
            case 'u': {
                uint32_t code_point = 0;
                if (!readHex4(code_point)) return false;
                if (code_point >= 0xD800u && code_point <= 0xDBFFu) {
                    // High surrogate: a low surrogate escape must follow immediately.
                    if (pos_ + 1 >= text_.size()) return fail("lone high surrogate in \\u escape");
                    if (text_[pos_] != '\\' || text_[pos_ + 1] != 'u') {
                        return fail("lone high surrogate in \\u escape");
                    }
                    pos_ += 2;
                    uint32_t low = 0;
                    if (!readHex4(low)) return false;
                    if (low < 0xDC00u || low > 0xDFFFu) {
                        return fail("invalid low surrogate in \\u escape");
                    }
                    code_point = 0x10000u + ((code_point - 0xD800u) << 10) + (low - 0xDC00u);
                } else if (code_point >= 0xDC00u && code_point <= 0xDFFFu) {
                    return fail("lone low surrogate in \\u escape");
                }
                if (!appendUtf8(out, code_point)) {
                    return fail("invalid code point in \\u escape");
                }
                break;
            }
            default:
                return fail("unknown escape sequence");
            }
        }
    }

    bool parseNumber(Value &out)
    {
        const size_t start = pos_;
        bool integer_literal = true;
        if (pos_ < text_.size() && text_[pos_] == '-') ++pos_;
        if (pos_ >= text_.size()) return fail("truncated number");
        if (text_[pos_] == '0') {
            ++pos_;
            if (pos_ < text_.size() && isDigit(text_[pos_])) {
                return fail("number has a leading zero");
            }
        } else if (isDigit1to9(text_[pos_])) {
            while (pos_ < text_.size() && isDigit(text_[pos_])) ++pos_;
        } else {
            return fail("invalid number");
        }
        if (pos_ < text_.size() && text_[pos_] == '.') {
            integer_literal = false;
            ++pos_;
            if (pos_ >= text_.size() || !isDigit(text_[pos_])) {
                return fail("missing digits after the decimal point");
            }
            while (pos_ < text_.size() && isDigit(text_[pos_])) ++pos_;
        }
        if (pos_ < text_.size() && (text_[pos_] == 'e' || text_[pos_] == 'E')) {
            integer_literal = false;
            ++pos_;
            if (pos_ < text_.size() && (text_[pos_] == '+' || text_[pos_] == '-')) ++pos_;
            if (pos_ >= text_.size() || !isDigit(text_[pos_])) {
                return fail("missing digits in the exponent");
            }
            while (pos_ < text_.size() && isDigit(text_[pos_])) ++pos_;
        }

        out = Value{};
        out.type = Type::Number;
        out.text = std::string(text_.substr(start, pos_ - start));
        out.integer_literal = integer_literal;
        if (integer_literal) {
            // Accumulate in uint64_t so the full int64_t range fits, including INT64_MIN
            // (-9223372036854775808), whose magnitude is not representable as int64_t.
            const bool negative = out.text[0] == '-';
            uint64_t magnitude = 0;
            bool fits = true;
            for (size_t i = negative ? 1u : 0u; i < out.text.size(); ++i) {
                const uint64_t digit = static_cast<uint64_t>(out.text[i] - '0');
                if (magnitude > (UINT64_MAX - digit) / 10) {
                    fits = false;
                    break;
                }
                magnitude = magnitude * 10 + digit;
            }
            const uint64_t limit = negative ? kInt64MinMagnitude : kInt64MaxMagnitude;
            if (fits && magnitude > limit) fits = false;
            out.integral_value = fits;
            if (!fits) {
                out.int_value = 0;
            } else if (!negative) {
                out.int_value = static_cast<int64_t>(magnitude);
            } else if (magnitude == kInt64MinMagnitude) {
                out.int_value = INT64_MIN;
            } else {
                out.int_value = -static_cast<int64_t>(magnitude);
            }
        }
        return true;
    }

    std::string_view text_;
    size_t pos_ = 0;
    std::string error_;
};

} // namespace detail

// Parse any RFC 8259 JSON value.  Returns false and fills ``error`` on the first violation.
//
// ``std::bad_alloc`` is deliberately rethrown: an out-of-memory condition is *not* a malformed
// document, and the caller (``parseConfig`` -> ``guardFailures``) maps it to
// IR_COMPUTATION_FAILED instead of misreporting the config as invalid.
inline bool parse(std::string_view text, Value &out, std::string &error)
{
    out = Value{};
    error.clear();
    try {
        detail::Parser parser(text);
        return parser.parseDocument(out, error);
    } catch (const std::bad_alloc &) {
        throw;
    } catch (const std::exception &ex) {
        error = std::string("JSON parser failure: ") + ex.what();
        return false;
    }
}

// Parse a document whose root must be a JSON object (what every DP100 config must be).
inline bool parseObject(std::string_view text, Value &out, std::string &error)
{
    if (!parse(text, out, error)) return false;
    if (!out.isObject()) {
        error = "JSON root must be an object";
        out = Value{};
        return false;
    }
    return true;
}

// --------------------------------------------------------------------------- object builder
// Minimal emission helper: insertion order is preserved, keys are escaped, and every value is
// validated by construction (no raw concatenation at the call sites).
class ObjectBuilder
{
public:
    ObjectBuilder &setString(std::string_view key, std::string_view value)
    {
        return append(key, quote(value));
    }

    ObjectBuilder &setInteger(std::string_view key, int64_t value)
    {
        return append(key, std::to_string(value));
    }

    ObjectBuilder &setBool(std::string_view key, bool value)
    {
        return append(key, value ? "true" : "false");
    }

    ObjectBuilder &setNull(std::string_view key)
    {
        return append(key, "null");
    }

    // Escape hatch for tests that must emit a synthesised (possibly invalid) JSON fragment.
    ObjectBuilder &setRaw(std::string_view key, std::string_view raw_json)
    {
        return append(key, std::string(raw_json));
    }

    std::string build() const
    {
        std::string out;
        out.reserve(body_.size() + 2);
        out.push_back('{');
        out += body_;
        out.push_back('}');
        return out;
    }

private:
    ObjectBuilder &append(std::string_view key, std::string value)
    {
        if (!body_.empty()) body_.push_back(',');
        body_ += quote(key);
        body_.push_back(':');
        body_ += std::move(value);
        return *this;
    }

    std::string body_;
};

} // namespace dp100_json
