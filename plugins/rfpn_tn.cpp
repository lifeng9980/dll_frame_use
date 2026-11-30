/*
 * Engineering-only offline metric plugin: RFPN high-frequency residual + temporal RMS.
 *
 * Method: plugin:ir_quality.rfpn_tn
 * Inputs: mean_map / noise_map (F64), valid_mask (U8).
 * Outputs: residual_map (F64), outlier_mask (U8) and four named scalars.
 *
 * The plugin is deliberately independent of the station/Recipe runtime. It links only
 * IRSDK::IR_analysis and calls the published IR_SpatialLowHighPassF64 primitive with a fixed
 * 15x15 box kernel. No file I/O, instrument access, threshold grading or JSON dependency.
 */
#include "IR_analysis.h"
#include "IR_plugin_cxx.hpp"

#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

constexpr int32_t kKernelSize = 15;
constexpr const char *kMethod = "plugin:ir_quality.rfpn_tn";
constexpr const char *kPluginId = "ir_quality.rfpn_tn";

void copy_message(char *err, int32_t err_bytes, const char *message) noexcept
{
    if (!err || err_bytes <= 0)
        return;
    const char *text = message ? message : "";
    std::size_t length = std::strlen(text);
    const std::size_t capacity = static_cast<std::size_t>(err_bytes - 1);
    if (length > capacity)
        length = capacity;
    std::memcpy(err, text, length);
    err[length] = '\0';
}

int32_t fail(int32_t status, char *err, int32_t err_bytes, const char *message) noexcept
{
    copy_message(err, err_bytes, message);
    return status;
}

bool is_space(char c) noexcept
{
    return c == ' ' || c == '\t' || c == '\r' || c == '\n';
}

/* The method has no tunable parameters. Accept only the host's default "{}" (or empty/NULL)
 * without pulling a JSON parser into the plugin. */
bool has_default_params(const char *params_json) noexcept
{
    const char *cursor = params_json;
    if (!cursor)
        return true;
    while (is_space(*cursor))
        ++cursor;
    if (*cursor == '\0')
        return true;
    if (*cursor != '{')
        return false;
    ++cursor;
    while (is_space(*cursor))
        ++cursor;
    if (*cursor != '}')
        return false;
    ++cursor;
    while (is_space(*cursor))
        ++cursor;
    return *cursor == '\0';
}

void compensated_add(long double value, long double &sum,
                      long double &compensation) noexcept
{
    const long double adjusted = value - compensation;
    const long double next = sum + adjusted;
    compensation = (next - sum) - adjusted;
    sum = next;
}

struct DoubleDouble {
    double hi;
    double lo;
};

DoubleDouble two_sum(double a, double b) noexcept
{
    const double sum = a + b;
    const double b_virtual = sum - a;
    const double error = (a - (sum - b_virtual)) + (b - b_virtual);
    return {sum, error};
}

DoubleDouble quick_two_sum(double a, double b) noexcept
{
    const double sum = a + b;
    return {sum, b - (sum - a)};
}

DoubleDouble two_product(double a, double b) noexcept
{
    const double product = a * b;
    return {product, std::fma(a, b, -product)};
}

DoubleDouble dd_add(DoubleDouble a, DoubleDouble b) noexcept
{
    DoubleDouble sum = two_sum(a.hi, b.hi);
    sum.lo += a.lo + b.lo;
    return quick_two_sum(sum.hi, sum.lo);
}

DoubleDouble dd_add_double(DoubleDouble a, double b) noexcept
{
    DoubleDouble sum = two_sum(a.hi, b);
    sum.lo += a.lo;
    return quick_two_sum(sum.hi, sum.lo);
}

DoubleDouble dd_negate(DoubleDouble value) noexcept
{
    return {-value.hi, -value.lo};
}

DoubleDouble dd_sub(DoubleDouble a, DoubleDouble b) noexcept
{
    return dd_add(a, dd_negate(b));
}

DoubleDouble dd_mul(DoubleDouble a, DoubleDouble b) noexcept
{
    DoubleDouble product = two_product(a.hi, b.hi);
    product.lo += a.hi * b.lo + a.lo * b.hi;
    return quick_two_sum(product.hi, product.lo);
}

DoubleDouble dd_square(DoubleDouble value) noexcept
{
    DoubleDouble product = two_product(value.hi, value.hi);
    product.lo += 2.0 * value.hi * value.lo;
    return quick_two_sum(product.hi, product.lo);
}

int dd_tristate(DoubleDouble value, double magnitude) noexcept
{
    // Double-double error is second order in the binary64 epsilon. Values outside this bound are
    // conclusive; values inside it are ambiguous and trigger the exact dyadic predicate below.
    const double epsilon = std::numeric_limits<double>::epsilon();
    const double bound = 64.0 * epsilon * epsilon * std::max(1.0, std::fabs(magnitude));
    if (value.hi > bound)
        return 1;
    if (value.hi < -bound)
        return -1;
    if (value.lo > bound)
        return 1;
    if (value.lo < -bound)
        return -1;
    return 0;
}

int dd_sign(DoubleDouble value) noexcept
{
    if (value.hi > 0.0)
        return 1;
    if (value.hi < 0.0)
        return -1;
    if (value.lo > 0.0)
        return 1;
    if (value.lo < 0.0)
        return -1;
    return 0;
}

constexpr std::size_t kExactLimbs = 136;

struct BigUInt {
    uint32_t limb[kExactLimbs]{};
    std::size_t used = 0;
};

void big_trim(BigUInt &value) noexcept
{
    while (value.used > 0 && value.limb[value.used - 1] == 0)
        --value.used;
}

bool big_is_zero(const BigUInt &value) noexcept
{
    return value.used == 0;
}

int big_compare(const BigUInt &a, const BigUInt &b) noexcept
{
    if (a.used != b.used)
        return a.used < b.used ? -1 : 1;
    for (std::size_t i = a.used; i > 0; --i) {
        if (a.limb[i - 1] != b.limb[i - 1])
            return a.limb[i - 1] < b.limb[i - 1] ? -1 : 1;
    }
    return 0;
}

BigUInt big_from_u64(uint64_t value) noexcept
{
    BigUInt result;
    while (value != 0) {
        result.limb[result.used++] = static_cast<uint32_t>(value);
        value >>= 32;
    }
    return result;
}

BigUInt big_shl(const BigUInt &value, unsigned bits) noexcept
{
    BigUInt result;
    if (value.used == 0)
        return result;
    const std::size_t limb_shift = bits / 32u;
    const unsigned bit_shift = bits % 32u;
    uint64_t carry = 0;
    for (std::size_t i = 0; i < value.used; ++i) {
        const std::size_t position = i + limb_shift;
        if (position >= kExactLimbs)
            break;
        const uint64_t current = (static_cast<uint64_t>(value.limb[i]) << bit_shift) | carry;
        result.limb[position] = static_cast<uint32_t>(current);
        carry = current >> 32;
    }
    const std::size_t next = value.used + limb_shift;
    if (carry != 0 && next < kExactLimbs)
        result.limb[next] = static_cast<uint32_t>(carry);
    result.used = std::min(kExactLimbs, next + (carry != 0 ? 1u : 0u));
    big_trim(result);
    return result;
}

BigUInt big_shr(const BigUInt &value, unsigned bits) noexcept
{
    BigUInt result;
    if (value.used == 0)
        return result;
    const std::size_t limb_shift = bits / 32u;
    const unsigned bit_shift = bits % 32u;
    if (limb_shift >= value.used)
        return result;
    const std::size_t out_used = value.used - limb_shift;
    for (std::size_t i = 0; i < out_used; ++i) {
        const std::size_t source_index = i + limb_shift;
        uint32_t high_bits = 0;
        if (bit_shift != 0 && source_index + 1 < value.used) {
            high_bits = static_cast<uint32_t>(
                static_cast<uint64_t>(value.limb[source_index + 1]) <<
                (32u - bit_shift));
        }
        result.limb[i] = (value.limb[source_index] >> bit_shift) | high_bits;
    }
    result.used = out_used;
    big_trim(result);
    return result;
}

BigUInt big_add(const BigUInt &a, const BigUInt &b) noexcept
{
    BigUInt result;
    const std::size_t count = std::max(a.used, b.used);
    uint64_t carry = 0;
    for (std::size_t i = 0; i < count; ++i) {
        const uint64_t left = i < a.used ? a.limb[i] : 0;
        const uint64_t right = i < b.used ? b.limb[i] : 0;
        const uint64_t sum = left + right + carry;
        result.limb[i] = static_cast<uint32_t>(sum);
        carry = sum >> 32;
    }
    result.used = count;
    if (carry != 0 && result.used < kExactLimbs)
        result.limb[result.used++] = static_cast<uint32_t>(carry);
    big_trim(result);
    return result;
}

BigUInt big_sub(const BigUInt &a, const BigUInt &b) noexcept
{
    BigUInt result;
    uint64_t borrow = 0;
    for (std::size_t i = 0; i < a.used; ++i) {
        const uint64_t left = a.limb[i];
        const uint64_t right = (i < b.used ? b.limb[i] : 0) + borrow;
        if (left < right) {
            result.limb[i] = static_cast<uint32_t>((left + (1ull << 32)) - right);
            borrow = 1;
        } else {
            result.limb[i] = static_cast<uint32_t>(left - right);
            borrow = 0;
        }
    }
    result.used = a.used;
    big_trim(result);
    return result;
}

BigUInt big_mul_u32(const BigUInt &value, uint32_t factor) noexcept
{
    BigUInt result;
    uint64_t carry = 0;
    for (std::size_t i = 0; i < value.used; ++i) {
        const uint64_t product =
            static_cast<uint64_t>(value.limb[i]) * factor + carry;
        result.limb[i] = static_cast<uint32_t>(product);
        carry = product >> 32;
    }
    result.used = value.used;
    if (carry != 0 && result.used < kExactLimbs)
        result.limb[result.used++] = static_cast<uint32_t>(carry);
    big_trim(result);
    return result;
}

BigUInt big_mul_u64(const BigUInt &value, uint64_t factor) noexcept
{
    BigUInt low = big_mul_u32(value, static_cast<uint32_t>(factor));
    const uint32_t high_factor = static_cast<uint32_t>(factor >> 32);
    if (high_factor == 0)
        return low;
    BigUInt high = big_shl(big_mul_u32(value, high_factor), 32);
    return big_add(low, high);
}

BigUInt big_mul(const BigUInt &a, const BigUInt &b) noexcept
{
    BigUInt result;
    if (a.used == 0 || b.used == 0)
        return result;
    for (std::size_t i = 0; i < a.used; ++i) {
        uint64_t carry = 0;
        for (std::size_t j = 0; j < b.used && i + j < kExactLimbs; ++j) {
            const uint64_t current =
                static_cast<uint64_t>(a.limb[i]) * b.limb[j] +
                result.limb[i + j] + carry;
            result.limb[i + j] = static_cast<uint32_t>(current);
            carry = current >> 32;
        }
        std::size_t position = i + b.used;
        while (carry != 0 && position < kExactLimbs) {
            const uint64_t current = static_cast<uint64_t>(result.limb[position]) + carry;
            result.limb[position] = static_cast<uint32_t>(current);
            carry = current >> 32;
            ++position;
        }
    }
    result.used = std::min(kExactLimbs, a.used + b.used + 1);
    big_trim(result);
    return result;
}

BigUInt big_square(const BigUInt &value) noexcept
{
    return big_mul(value, value);
}

BigUInt big_floor_sqrt(const BigUInt &value) noexcept
{
    BigUInt remainder = value;
    BigUInt result;
    BigUInt bit = big_from_u64(1);
    while (big_compare(big_shl(bit, 2), remainder) <= 0)
        bit = big_shl(bit, 2);
    while (!big_is_zero(bit)) {
        const BigUInt trial = big_add(result, bit);
        if (big_compare(remainder, trial) >= 0) {
            remainder = big_sub(remainder, trial);
            result = big_add(big_shr(result, 1), bit);
        } else {
            result = big_shr(result, 1);
        }
        bit = big_shr(bit, 2);
    }
    return result;
}

struct SignedBig {
    BigUInt magnitude;
    int sign = 0;
};

SignedBig signed_from_double(double value) noexcept
{
    uint64_t bits = 0;
    std::memcpy(&bits, &value, sizeof(bits));
    const uint64_t fraction = bits & ((1ull << 52) - 1);
    const uint64_t exponent_bits = (bits >> 52) & 0x7ffu;
    BigUInt magnitude;
    if (exponent_bits == 0) {
        if (fraction == 0)
            return {};
        magnitude = big_from_u64(fraction);
    } else {
        const uint64_t significand = (1ull << 52) | fraction;
        magnitude = big_shl(big_from_u64(significand),
                            static_cast<unsigned>(exponent_bits - 1));
    }
    if (magnitude.used == 0)
        return {};
    return {magnitude, (bits >> 63) != 0 ? -1 : 1};
}

SignedBig signed_negate(SignedBig value) noexcept
{
    value.sign = -value.sign;
    return value;
}

SignedBig signed_add(SignedBig a, SignedBig b) noexcept
{
    if (a.sign == 0)
        return b;
    if (b.sign == 0)
        return a;
    if (a.sign == b.sign)
        return {big_add(a.magnitude, b.magnitude), a.sign};
    const int comparison = big_compare(a.magnitude, b.magnitude);
    if (comparison == 0)
        return {};
    if (comparison > 0)
        return {big_sub(a.magnitude, b.magnitude), a.sign};
    return {big_sub(b.magnitude, a.magnitude), b.sign};
}

SignedBig signed_sub(SignedBig a, SignedBig b) noexcept
{
    return signed_add(a, signed_negate(b));
}

bool exact_outlier(const SignedBig &sum, const BigUInt &threshold, uint64_t count,
                   double residual) noexcept
{
    const SignedBig value = signed_from_double(residual);
    const SignedBig scaled{big_mul_u64(value.magnitude, count), value.sign};
    const SignedBig delta = signed_sub(scaled, sum);
    return delta.sign != 0 && big_compare(delta.magnitude, threshold) > 0;
}

bool is_cancelled(const IRHostCallbacks *host) noexcept
{
    return host && host->is_cancelled &&
           host->is_cancelled(host->host_ctx) != 0;
}

int32_t cancelled(char *err, int32_t err_bytes) noexcept
{
    return fail(IR_CANCELLED, err, err_bytes, "rfpn_tn computation cancelled");
}

int32_t checked_count(int32_t rows, int32_t cols, uint64_t *count) noexcept
{
    if (!count || rows <= 0 || cols <= 0)
        return IR_BAD_ARGUMENT;
    const uint64_t width = static_cast<uint64_t>(cols);
    const uint64_t height = static_cast<uint64_t>(rows);
    if (height > UINT64_MAX / width)
        return IR_BAD_ARGUMENT;
    *count = width * height;
    return IR_OK;
}

int32_t get_typed_slot(const IRHostCallbacks *host, const char *key, int32_t expected_kind,
                       IRSlotView *view, char *err, int32_t err_bytes) noexcept
{
    if (!host || !host->get_slot || !key || !view)
        return IR_NULL_POINTER;

    const int32_t status = host->get_slot(host->host_ctx, key, view);
    if (status != IR_OK)
        return status;
    if (view->slot_kind != expected_kind)
        return fail(IR_BAD_ARGUMENT, err, err_bytes, "rfpn_tn input slot kind mismatch");

    const IRArrayView &array = view->array;
    if (!array.data || array.width <= 0 || array.height <= 0 || array.frames != 1)
        return fail(IR_BAD_ARGUMENT, err, err_bytes,
                    "rfpn_tn derived input must be a non-empty 2D single-frame array");
    if (view->valid_bits != 0 || view->stamps != nullptr ||
        view->opaque_data != nullptr || view->opaque_byte_size != 0)
        return fail(IR_BAD_ARGUMENT, err, err_bytes,
                    "rfpn_tn derived input must not carry frame/opaque metadata");

    uint64_t count = 0;
    if (checked_count(array.height, array.width, &count) != IR_OK)
        return fail(IR_BAD_ARGUMENT, err, err_bytes, "rfpn_tn input dimensions overflow");

    if (expected_kind == IR_PLUGIN_SLOT_DOUBLE_MAP) {
        if (array.data_type != IR_TYPE_F64)
            return fail(IR_UNSUPPORTED, err, err_bytes,
                        "rfpn_tn double_map input must be IR_TYPE_F64");
        if (count > UINT64_MAX / sizeof(double) ||
            array.byte_size < count * sizeof(double))
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn double_map input is smaller than width*height*8");
    } else if (expected_kind == IR_PLUGIN_SLOT_BYTE_MASK) {
        if (array.data_type != IR_TYPE_U8)
            return fail(IR_UNSUPPORTED, err, err_bytes,
                        "rfpn_tn byte_mask input must be IR_TYPE_U8");
        if (array.byte_size < count)
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn byte_mask input is smaller than width*height");
    } else {
        return fail(IR_UNSUPPORTED, err, err_bytes,
                    "rfpn_tn only accepts F64 maps and U8 masks");
    }
    return IR_OK;
}

int32_t prepare(const IRPrepareCallbacks *callbacks, const char *params_json,
                char *err, int32_t err_bytes) noexcept
{
    return ir_plugin_guard(err, err_bytes, [&]() -> int32_t {
        if (!callbacks || !callbacks->prepare_ctx || !callbacks->require_input_slot ||
            !callbacks->bind_output_slot || !callbacks->declare_scalar_output)
            return IR_NULL_POINTER;
        if (!has_default_params(params_json))
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn has no tunable parameters; params_json must be {}");

        struct InputSpec {
            const char *key;
            int32_t kind;
        };
        const InputSpec inputs[] = {
            {"mean_map", IR_PLUGIN_SLOT_DOUBLE_MAP},
            {"noise_map", IR_PLUGIN_SLOT_DOUBLE_MAP},
            {"valid_mask", IR_PLUGIN_SLOT_BYTE_MASK},
        };
        for (const InputSpec &input : inputs) {
            int32_t bound = 0;
            const int32_t status = callbacks->require_input_slot(
                callbacks->prepare_ctx, input.key, input.kind, 1, &bound);
            if (status != IR_OK)
                return status;
            if (!bound)
                return fail(IR_BAD_ARGUMENT, err, err_bytes,
                            "rfpn_tn required input was not bound");
        }

        struct OutputSpec {
            const char *key;
            int32_t kind;
        };
        const OutputSpec outputs[] = {
            {"residual_map", IR_PLUGIN_SLOT_DOUBLE_MAP},
            {"outlier_mask", IR_PLUGIN_SLOT_BYTE_MASK},
        };
        for (const OutputSpec &output : outputs) {
            int32_t bound = 0;
            const int32_t status = callbacks->bind_output_slot(
                callbacks->prepare_ctx, output.key, output.kind, 1, &bound);
            if (status != IR_OK)
                return status;
            if (!bound)
                return fail(IR_BAD_ARGUMENT, err, err_bytes,
                            "rfpn_tn required output was not bound");
        }

        struct ScalarSpec {
            const char *suffix;
            const char *unit;
        };
        const ScalarSpec scalars[] = {
            {".hf_rfpn_dn", "DN"},
            {".tn_rms_dn", "DN"},
            {".ratio", "1"},
            {".valid_count", "pixel"},
        };
        for (const ScalarSpec &scalar : scalars) {
            const int32_t status = callbacks->declare_scalar_output(
                callbacks->prepare_ctx, scalar.suffix, scalar.unit);
            if (status != IR_OK)
                return status;
        }
        return IR_OK;
    });
}

int32_t execute(const IRHostCallbacks *host, IRGeometry geometry, const char *params_json,
                char *err, int32_t err_bytes) noexcept
{
    return ir_plugin_guard(err, err_bytes, [&]() -> int32_t {
        if (!host || !host->host_ctx || !host->get_slot || !host->alloc_double_map ||
            !host->alloc_byte_mask || !host->emit_scalar)
            return IR_NULL_POINTER;
        if (!has_default_params(params_json))
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn has no tunable parameters; params_json must be {}");
        if (is_cancelled(host))
            return cancelled(err, err_bytes);

        IRSlotView mean_view{};
        IRSlotView noise_view{};
        IRSlotView mask_view{};
        int32_t status = get_typed_slot(host, "mean_map", IR_PLUGIN_SLOT_DOUBLE_MAP,
                                        &mean_view, err, err_bytes);
        if (status != IR_OK)
            return status;
        status = get_typed_slot(host, "noise_map", IR_PLUGIN_SLOT_DOUBLE_MAP,
                                &noise_view, err, err_bytes);
        if (status != IR_OK)
            return status;
        status = get_typed_slot(host, "valid_mask", IR_PLUGIN_SLOT_BYTE_MASK,
                                &mask_view, err, err_bytes);
        if (status != IR_OK)
            return status;

        const int32_t rows = mean_view.array.height;
        const int32_t cols = mean_view.array.width;
        if (noise_view.array.width != cols || noise_view.array.height != rows ||
            mask_view.array.width != cols || mask_view.array.height != rows)
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn inputs must share the same width and height");
        if (geometry.width != cols || geometry.height != rows)
            return fail(IR_BAD_ARGUMENT, err, err_bytes,
                        "rfpn_tn geometry does not match the input maps");

        uint64_t count64 = 0;
        status = checked_count(rows, cols, &count64);
        if (status != IR_OK)
            return fail(status, err, err_bytes, "rfpn_tn input dimensions overflow");
        if (count64 > static_cast<uint64_t>(SIZE_MAX))
            return fail(IR_BAD_ARGUMENT, err, err_bytes, "rfpn_tn input is too large");
        const std::size_t count = static_cast<std::size_t>(count64);
        const double *mean_map = static_cast<const double *>(mean_view.array.data);
        const double *noise_map = static_cast<const double *>(noise_view.array.data);
        const uint8_t *valid_mask = static_cast<const uint8_t *>(mask_view.array.data);

        // Effective domain: caller mask + finite mean + finite non-negative noise. This derived
        // mask is handed to the SDK spatial primitive so only valid neighbourhoods are aggregated.
        std::vector<uint8_t> effective(count, 0);
        std::size_t effective_count = 0;
        for (std::size_t i = 0; i < count; ++i) {
            if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                return cancelled(err, err_bytes);
            const bool valid = valid_mask[i] != 0 && std::isfinite(mean_map[i]) &&
                               std::isfinite(noise_map[i]) && noise_map[i] >= 0.0;
            effective[i] = valid ? 1 : 0;
            if (valid)
                ++effective_count;
        }
        if (effective_count == 0)
            throw std::runtime_error(
                "rfpn_tn has no valid pixels after mask/finite/non-negative-noise filtering");

        // The host allocators return host-owned scratch. We may write it directly: the host only
        // publishes it to caller buffers after execute() returns IR_OK.
        double *residual_out = nullptr;
        uint8_t *outlier_out = nullptr;
        status = host->alloc_double_map(host->host_ctx, "residual_map", cols, rows,
                                        &residual_out);
        if (status != IR_OK)
            return status;
        if (!residual_out)
            return fail(IR_NULL_POINTER, err, err_bytes,
                        "rfpn_tn residual_map allocation returned null");
        status = host->alloc_byte_mask(host->host_ctx, "outlier_mask", cols, rows,
                                       &outlier_out);
        if (status != IR_OK)
            return status;
        if (!outlier_out)
            return fail(IR_NULL_POINTER, err, err_bytes,
                        "rfpn_tn outlier_mask allocation returned null");

        char sdk_error[512]{};
        status = IR_SpatialLowHighPassF64(
            mean_map, effective.data(), rows, cols, static_cast<int64_t>(count),
            IR_SPATIAL_FILTER_BOX_MEAN, kKernelSize, kKernelSize,
            nullptr, residual_out, sdk_error, static_cast<int32_t>(sizeof(sdk_error)));
        if (status != IR_OK) {
            const char *text = sdk_error[0] != '\0'
                ? sdk_error
                : "IR_SpatialLowHighPassF64 failed while computing rfpn_tn residual";
            return fail(status, err, err_bytes, text);
        }
        if (is_cancelled(host))
            return cancelled(err, err_bytes);

        // Omega is exactly the effective domain above. A zero residual is a real observation and
        // stays in RFPN/TN/valid_count; only non-finite residuals are a computation failure.
        double residual_max_abs = 0.0;
        double max_noise = 0.0;
        for (std::size_t i = 0; i < count; ++i) {
            if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                return cancelled(err, err_bytes);
            if (!effective[i])
                continue;
            if (!std::isfinite(residual_out[i]))
                throw std::runtime_error("rfpn_tn residual contains a non-finite value");
            const double magnitude = std::fabs(residual_out[i]);
            if (magnitude > residual_max_abs)
                residual_max_abs = magnitude;
            if (noise_map[i] > max_noise)
                max_noise = noise_map[i];
        }

        // Power-of-two scaling is exact in binary, so the dimensionless residuals below preserve
        // the actual binary relation used by the strict >3*sigma decision.
        double residual_scale = 0.0;
        if (residual_max_abs > 0.0) {
            int exponent = 0;
            std::frexp(residual_max_abs, &exponent);
            residual_scale = std::ldexp(1.0, exponent - 1);
            if (!(residual_scale > 0.0) || !std::isfinite(residual_scale))
                residual_scale = residual_max_abs;
        }

        const long double sample_count = static_cast<long double>(effective_count);
        DoubleDouble scaled_sum{0.0, 0.0};
        DoubleDouble scaled_square_sum{0.0, 0.0};
        if (residual_scale > 0.0) {
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i])
                    continue;
                const double scaled = residual_out[i] / residual_scale;
                scaled_sum = dd_add_double(scaled_sum, scaled);
                scaled_square_sum = dd_add(scaled_square_sum,
                                           two_product(scaled, scaled));
            }
        }
        const double scaled_mean = static_cast<double>(effective_count) > 0.0
            ? (scaled_sum.hi + scaled_sum.lo) / static_cast<double>(effective_count)
            : 0.0;

        // Center and scale before squaring. sigma is formed in the dimensionless domain and only
        // multiplied back once, so 1e-200 residuals cannot underflow and 1e200 cannot overflow.
        double max_abs_deviation = 0.0;
        if (residual_scale > 0.0) {
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i])
                    continue;
                const double deviation =
                    residual_out[i] / residual_scale - scaled_mean;
                const double magnitude = std::fabs(deviation);
                if (magnitude > max_abs_deviation)
                    max_abs_deviation = magnitude;
            }
        }

        double sigma_scaled = 0.0;
        long double noise_scaled_sq_sum = 0.0L;
        if (max_abs_deviation > 0.0) {
            long double deviation_sq_sum = 0.0L;
            long double compensation = 0.0L;
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i])
                    continue;
                const double normalized =
                    (residual_out[i] / residual_scale - scaled_mean) / max_abs_deviation;
                const double square = normalized * normalized;
                compensated_add(static_cast<long double>(square), deviation_sq_sum,
                                compensation);
                compensated_add(static_cast<long double>(std::fma(normalized, normalized,
                                                                 -square)),
                                deviation_sq_sum, compensation);
                if (max_noise > 0.0) {
                    const long double normalized_noise =
                        static_cast<long double>(noise_map[i]) /
                        static_cast<long double>(max_noise);
                    noise_scaled_sq_sum += normalized_noise * normalized_noise;
                }
            }
            const long double scaled_sigma_sq = deviation_sq_sum / sample_count;
            sigma_scaled = max_abs_deviation *
                std::sqrt(static_cast<double>(scaled_sigma_sq));
        } else if (max_noise > 0.0) {
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i])
                    continue;
                const long double normalized_noise =
                    static_cast<long double>(noise_map[i]) /
                    static_cast<long double>(max_noise);
                noise_scaled_sq_sum += normalized_noise * normalized_noise;
            }
        }

        const double sigma_hf = residual_scale * sigma_scaled;
        const double sigma_t = max_noise > 0.0
            ? max_noise * std::sqrt(static_cast<double>(noise_scaled_sq_sum / sample_count))
            : 0.0;
        if (!std::isfinite(static_cast<double>(scaled_mean)) ||
            !std::isfinite(sigma_hf) || !std::isfinite(sigma_t)) {
            throw std::runtime_error("rfpn_tn statistics are not representable as finite doubles");
        }
        if (sigma_t <= 0.0)
            throw std::runtime_error("rfpn_tn temporal-noise RMS is zero for the valid domain");
        const double ratio = sigma_hf / sigma_t;
        if (!std::isfinite(ratio))
            throw std::runtime_error("rfpn_tn ratio is not representable as a finite double");

        // Strict >3*sigma criterion: (n*R_i - S)^2 > 9*(n*Q - S^2), S=sum(R), Q=sum(R^2).
        // Double-double is the fast path. Its own eps^2 roundoff band triggers a one-time exact
        // dyadic fallback, which never treats a real binary64 exceedance as equality.
        const DoubleDouble count_dd{static_cast<double>(effective_count), 0.0};
        const DoubleDouble n_q_dd = dd_mul(count_dd, scaled_square_sum);
        const DoubleDouble s_sq_dd = dd_square(scaled_sum);
        const DoubleDouble variance = dd_sub(n_q_dd, s_sq_dd);
        const double variance_magnitude =
            std::max({1.0, std::fabs(n_q_dd.hi), std::fabs(s_sq_dd.hi)});
        const int variance_decision = dd_tristate(variance, variance_magnitude);
        const bool has_variance = sigma_scaled > 0.0;
        const bool exact_required = has_variance && variance_decision <= 0;
        const DoubleDouble rhs = dd_mul(DoubleDouble{9.0, 0.0}, variance);
        bool ambiguous = exact_required;
        for (std::size_t i = 0; i < count; ++i) {
            if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                return cancelled(err, err_bytes);
            if (!has_variance || !effective[i] || residual_scale <= 0.0) {
                outlier_out[i] = 0;
                continue;
            }
            const DoubleDouble scaled{residual_out[i] / residual_scale, 0.0};
            const DoubleDouble lhs = dd_sub(dd_mul(count_dd, scaled), scaled_sum);
            const DoubleDouble difference = dd_sub(dd_square(lhs), rhs);
            const int decision = dd_tristate(difference, rhs.hi);
            if (decision > 0)
                outlier_out[i] = 1;
            else if (decision < 0)
                outlier_out[i] = 0;
            else {
                outlier_out[i] = 0;
                ambiguous = true;
            }
        }

        if (ambiguous && has_variance) {
            // One-time exact aggregate in the binary64 unit 2^-1074 (normal shift=exponent_bits-1,
            // subnormal shift=0). Candidate values only need n*A_i - S; the fixed threshold caches
            // floor_sqrt(9*(nQ-S^2)), so there is no per-pixel square or whole-image rescan.
            SignedBig exact_sum{};
            BigUInt exact_square_sum{};
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i])
                    continue;
                const SignedBig value = signed_from_double(residual_out[i]);
                exact_sum = signed_add(exact_sum, value);
                exact_square_sum = big_add(exact_square_sum,
                                           big_square(value.magnitude));
            }
            const uint64_t exact_count = static_cast<uint64_t>(effective_count);
            const BigUInt n_q = big_mul_u64(exact_square_sum, exact_count);
            const BigUInt s_sq = big_square(exact_sum.magnitude);
            const BigUInt variance_exact = big_sub(n_q, s_sq);
            const BigUInt threshold = big_floor_sqrt(
                big_mul_u64(variance_exact, 9));
            for (std::size_t i = 0; i < count; ++i) {
                if ((i & 0x3FFFu) == 0 && is_cancelled(host))
                    return cancelled(err, err_bytes);
                if (!effective[i]) {
                    outlier_out[i] = 0;
                    continue;
                }
                outlier_out[i] = exact_outlier(
                    exact_sum, threshold, exact_count, residual_out[i]) ? 1 : 0;
            }
        }

        struct ScalarValue {
            const char *suffix;
            double value;
        };
        const ScalarValue scalars[] = {
            {".hf_rfpn_dn", sigma_hf},
            {".tn_rms_dn", sigma_t},
            {".ratio", ratio},
            {".valid_count", static_cast<double>(effective_count)},
        };
        for (const ScalarValue &scalar : scalars) {
            status = host->emit_scalar(host->host_ctx, scalar.suffix, scalar.value);
            if (status != IR_OK)
                return status;
        }
        return IR_OK;
    });
}

} // namespace

extern "C" IR_PLUGIN_EXPORT int32_t ir_plugin_query(const IRMetricPlugin **out_list,
                                                    uint32_t *out_count) noexcept
{
    if (!out_list || !out_count)
        return IR_NULL_POINTER;
    static const IRMetricPlugin plugin{
        IR_PLUGIN_ABI_VERSION,
        kPluginId,
        kMethod,
        "mean_map",
        &prepare,
        &execute,
    };
    *out_list = &plugin;
    *out_count = 1;
    return IR_OK;
}
