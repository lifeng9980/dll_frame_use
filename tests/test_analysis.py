import os

import numpy as np
import pytest

from irworkbench.analysis import (apply_nuc, frame_statistics, noise3d, two_point_nuc,
                                  burst_metrics, noise3d_blind_pixels, threshold_blind_pixels)


@pytest.fixture(scope="module")
def sdk():
    prefix = os.environ.get("IRWORKBENCH_TEST_SDK")
    if not prefix:
        pytest.skip("IRWORKBENCH_TEST_SDK must point to the frozen SDK installation")
    from irworkbench.sdk import load_installed_sdk

    return load_installed_sdk(prefix)


@pytest.mark.parametrize(("dtype", "offset"), [(np.uint16, 40000), (np.uint32, 2**27)])
def test_frame_statistics_matches_numpy_for_original_unsigned_data(sdk, dtype, offset):
    frames = np.arange(48, dtype=dtype).reshape(4, 3, 4) + dtype(offset)

    result = frame_statistics(sdk, frames)

    np.testing.assert_allclose(result.mean_map, frames.mean(axis=0))
    np.testing.assert_allclose(result.noise_map, frames.std(axis=0))
    assert result.mean_dn == pytest.approx(frames.mean())
    assert result.temporal_noise_dn == pytest.approx(frames.std(axis=0).mean())
    assert result.spatial_rms_dn == pytest.approx(frames.mean(axis=0).std())


def test_sample_statistics_uses_n_minus_one(sdk):
    frames = np.array([[[2, 4]], [[6, 8]]], dtype=np.uint16)

    result = frame_statistics(sdk, frames, sample_std=True)

    np.testing.assert_allclose(result.noise_map, frames.std(axis=0, ddof=1))


def test_two_point_nuc_matches_the_explicit_gain_and_offset(sdk):
    low = np.array([[10, 20], [20, 40]], dtype=np.float64)
    high = low + np.array([[10, 20], [10, 40]], dtype=np.float64)
    expected_k = (high.mean() - low.mean()) / (high - low)
    expected_b = low.mean() - expected_k * low

    result = two_point_nuc(sdk, low, high)

    np.testing.assert_allclose(result.k_map, expected_k)
    np.testing.assert_allclose(result.b_map, expected_b)
    independent = (low + 2 * high) / 3
    np.testing.assert_allclose(apply_nuc(sdk, independent, result), expected_k * independent + expected_b)


def test_noise3d_all_seven_nonzero_components_match_hand_derived_values(sdk):
    frames = np.array([[[10, 20], [30, 40]], [[14, 22], [38, 42]]], dtype=np.uint16)
    result = noise3d(sdk, frames)
    variances = dict(t=8., i=220.5, j=32., ij=1/3, ti=1/3, tj=4/3, tij=2/7)
    assert result.components_dn == pytest.approx({k: np.sqrt(v) for k, v in variances.items()})
    assert result.total_dn == pytest.approx(np.sqrt(sum(variances.values())))
    assert result.global_mean_dn == 27
    np.testing.assert_allclose(result.map_ij, [[-.5, .5], [.5, -.5]])
    np.testing.assert_allclose(result.map_ti, [[.5, -.5], [-.5, .5]])
    np.testing.assert_allclose(result.map_tj, [[-1., 1.], [1., -1.]])


def inputs(dtype=np.uint16):
    low = np.array([[100, 200], [300, 400]], dtype=dtype)
    response = np.array([[100, 200], [100, 400]], dtype=dtype)
    high = low + response
    mean = low + response // 2 + np.array([[1, 4], [9, 8]], dtype=dtype)
    amplitude = np.array([[1, 2], [3, 4]], dtype=dtype)
    evaluation = np.stack([mean - amplitude, mean + amplitude])
    return np.stack([low, low]), np.stack([high, high]), evaluation


@pytest.mark.parametrize('dtype', [np.uint16, np.uint32])
@pytest.mark.parametrize('masked', [False, True])
def test_burst_metrics_match_independent_population_formulas(sdk, dtype, masked):
    low, high, evaluation = inputs(dtype)
    mask = np.array([[1, 1], [1, 0]], dtype=np.uint8) if masked else np.ones((2,2), dtype=np.uint8)
    valid = mask.astype(bool)
    low_mean, high_mean = low.mean(0), high.mean(0)
    mean, sigma = evaluation.mean(0), evaluation.std(0, ddof=0)
    reference = (high_mean-low_mean)[valid].mean()
    k = reference / (high_mean-low_mean)
    b = low_mean[valid].mean() - k * low_mean
    corrected = evaluation * k + b
    corrected_mean, corrected_noise = corrected.mean(0), corrected.std(0, ddof=0)
    rfpn = corrected_mean[valid].std(ddof=0)
    denoised = np.sqrt(max(0., rfpn**2 - (corrected_noise[valid]**2).mean()/len(evaluation)))
    result = burst_metrics(sdk, low, high, evaluation, delta_t_c=10, volts_per_dn=.002, valid_mask=mask)
    assert result.mean_dn == pytest.approx(mean[valid].mean())
    assert result.tn_mean_dn == pytest.approx(sigma[valid].mean())
    assert result.tn_rms_dn == pytest.approx(np.sqrt((sigma[valid]**2).mean()))
    assert result.estimated_netd_mk == pytest.approx(1000*10*sigma[valid].mean()/reference)
    assert result.rfpn_dn == pytest.approx(rfpn)
    assert result.rfpn_v == pytest.approx(rfpn*.002)
    assert result.rfpn_denoised_dn == pytest.approx(denoised)
    assert result.rfpn_denoised_v == pytest.approx(denoised*.002)
    assert result.evaluation_frame_count == 2
    assert result.valid_pixel_count == int(mask.sum())
    for name, expected in [('low_mean_map',low_mean),('high_mean_map',high_mean),
                           ('evaluation_mean_map',mean),('noise_map',sigma)]:
        np.testing.assert_allclose(getattr(result,name),expected)
    for name, expected in [('k_map',k),('b_map',b),('nuc_mean_map',corrected_mean),('nuc_noise_map',corrected_noise)]:
        np.testing.assert_allclose(getattr(result,name)[valid],expected[valid])
    np.testing.assert_array_equal(result.valid_mask,mask)
    assert result.temporal_ddof == 0 and result.spatial_ddof == 0


def test_burst_variance_subtraction_clamps_to_zero(sdk):
    low = np.full((2,2,2),100,dtype=np.uint16)
    high = low+100
    evaluation = np.array([[[140,140],[140,140]],[[160,160],[160,160]]],dtype=np.uint16)
    result=burst_metrics(sdk,low,high,evaluation,delta_t_c=10,volts_per_dn=.001)
    assert result.tn_mean_dn == 10
    assert result.rfpn_dn == 0 and result.rfpn_denoised_dn == 0


@pytest.mark.parametrize('parameter,value',[('delta_t_c',0),('delta_t_c',-1),('delta_t_c',np.nan),
    ('delta_t_c',True),('volts_per_dn',0),('volts_per_dn',np.inf)])
def test_burst_requires_explicit_positive_finite_physical_inputs(sdk,parameter,value):
    values=dict(delta_t_c=10,volts_per_dn=.001)
    values[parameter]=value
    with pytest.raises(ValueError):
        burst_metrics(sdk,*inputs(),**values)


def test_burst_rejects_zero_response_unless_explicitly_masked(sdk):
    low,high,evaluation=inputs()
    high[:,0,0]=low[:,0,0]
    with pytest.raises(ValueError,match='response'):
        burst_metrics(sdk,low,high,evaluation,delta_t_c=10,volts_per_dn=.001)
    mask=np.array([[0,1],[1,1]],dtype=np.uint8)
    assert burst_metrics(sdk,low,high,evaluation,delta_t_c=10,volts_per_dn=.001,valid_mask=mask).valid_pixel_count==3


def test_burst_rejects_empty_mask_shape_mismatch_single_frame_and_reversed_response(sdk):
    low,high,evaluation=inputs()
    options=dict(delta_t_c=10,volts_per_dn=.001)
    with pytest.raises(ValueError,match='valid'):
        burst_metrics(sdk,low,high,evaluation,valid_mask=np.zeros((2,2),dtype=np.uint8),**options)
    with pytest.raises(ValueError,match='shape'):
        burst_metrics(sdk,low,high[:,:,:1],evaluation,**options)
    with pytest.raises(ValueError,match='2'):
        burst_metrics(sdk,low,high,evaluation[:1],**options)
    with pytest.raises(ValueError,match='response'):
        burst_metrics(sdk,high,low,evaluation,**options)


def test_noise3d_blind_pixels_matches_noise_first_then_response_reference(sdk):
    low=np.full((2,3),1000.)
    high=np.array([[1100,1100,1100],[1100,1300,1999]],dtype=float)
    noise=np.array([[2,2,2],[2,2,8]],dtype=float)
    result=noise3d_blind_pixels(sdk,low,high,noise,response_lower_mul=.5,response_upper_mul=1.5,
        noise_lower_mul=.5,noise_upper_mul=1.5,k_epsilon=1e-6)
    np.testing.assert_array_equal(result.response_blind_mask,[[0,0,0],[0,1,0]])
    np.testing.assert_array_equal(result.noise_blind_mask,[[0,0,0],[0,0,1]])
    np.testing.assert_array_equal(result.total_blind_mask,[[0,0,0],[0,1,1]])
    np.testing.assert_array_equal(result.valid_mask,1-result.total_blind_mask)
    np.testing.assert_allclose(result.k_map[result.valid_mask.astype(bool)],140/(100+1e-6))
    assert result.response_mean_dn == 140 and result.noise_mean_dn == 3
    assert result.b_avg_dn == 1000 and result.bad_pixel_count == 2
    np.testing.assert_array_equal(result.offset_reference_map,low)


def test_absolute_response_noise_thresholds_are_inclusive_and_masks_are_explicit(sdk):
    response=np.array([[10,20,9],[21,np.nan,15]],dtype=float)
    noise=np.array([[0,2,1],[1,1,3]],dtype=float)
    base=np.array([[1,1,1],[1,1,0]],dtype=np.uint8)
    result=threshold_blind_pixels(sdk,response,noise,response_min_dn=10,response_max_dn=20,noise_max_dn=2,valid_mask=base)
    np.testing.assert_array_equal(result.response_blind_mask,[[0,0,1],[1,1,0]])
    np.testing.assert_array_equal(result.noise_blind_mask,[[0,0,0],[0,0,0]])
    np.testing.assert_array_equal(result.total_blind_mask,[[0,0,1],[1,1,1]])
    np.testing.assert_array_equal(result.valid_mask,1-result.total_blind_mask)
    assert result.bad_pixel_count==4


def test_threshold_noise_excludes_negative_nonfinite_and_over_limit(sdk):
    response=np.full((2,3),15.)
    noise=np.array([[-1,np.nan,3],[0,1,2]],dtype=float)
    result=threshold_blind_pixels(sdk,response,noise,response_min_dn=10,response_max_dn=20,noise_max_dn=2)
    np.testing.assert_array_equal(result.noise_blind_mask,[[1,1,1],[0,0,0]])
    assert result.bad_pixel_count==3


@pytest.mark.parametrize('kind',['noise3d','absolute'])
def test_blind_wrappers_reject_mismatched_maps_and_inverted_thresholds(sdk,kind):
    if kind=='noise3d':
        fn=noise3d_blind_pixels
        options=dict(response_lower_mul=2,response_upper_mul=1,noise_lower_mul=.5,noise_upper_mul=1.5,k_epsilon=1e-6)
    else:
        fn=threshold_blind_pixels
        options=dict(response_min_dn=20,response_max_dn=10,noise_max_dn=2)
    args=[np.ones((2,2))]*(3 if kind=='noise3d' else 2)
    with pytest.raises(ValueError):
        fn(sdk,*args,**options)


def test_noise3d_filter_can_identify_zero_response_pixels_before_gain_build(sdk):
    low=np.full((2,3),100.)
    high=np.array([[100,200,200],[200,200,200]],dtype=float)
    noise=np.ones((2,3))
    result=noise3d_blind_pixels(sdk,low,high,noise,response_lower_mul=.5,response_upper_mul=1.5,
                              noise_lower_mul=.5,noise_upper_mul=1.5,k_epsilon=0)
    assert result.total_blind_mask[0,0]==1 and result.k_map[0,0]==0
    assert result.bad_pixel_count==1
    assert result.response_mean_dn==pytest.approx(500/6)


def test_noise3d_filters_fail_with_original_sdk_error_when_too_few_pixels_remain(sdk):
    with pytest.raises(sdk.binding.SdkCallError):
        noise3d_blind_pixels(sdk,np.ones((2,2)),np.full((2,2),2.),np.ones((2,2)),
            response_lower_mul=.5,response_upper_mul=1.5,noise_lower_mul=2,noise_upper_mul=3,k_epsilon=0)


@pytest.mark.parametrize('api',['burst','threshold','noise3d'])
def test_physical_and_threshold_scalars_reject_strings(sdk,api):
    with pytest.raises(ValueError):
        if api=='burst':
            burst_metrics(sdk,*inputs(),delta_t_c='10',volts_per_dn=.001)
        elif api=='threshold':
            threshold_blind_pixels(sdk,np.ones((2,2)),np.ones((2,2)),
                response_min_dn='0',response_max_dn=2,noise_max_dn=2)
        else:
            noise3d_blind_pixels(sdk,np.ones((2,2)),np.full((2,2),2.),np.ones((2,2)),
                response_lower_mul='.5',response_upper_mul=1.5,noise_lower_mul=.5,noise_upper_mul=1.5,k_epsilon=0)


def test_threshold_all_blind_is_valid_output_without_minimum_pixel_policy(sdk):
    result=threshold_blind_pixels(sdk,np.zeros((2,2)),np.zeros((2,2)),
        response_min_dn=1,response_max_dn=2,noise_max_dn=0)
    assert result.bad_pixel_count==4 and not result.valid_mask.any()


@pytest.mark.parametrize('api',['burst','threshold'])
@pytest.mark.parametrize('mask',[np.ones((1,2),dtype=np.uint8),np.array([[1,1],[1,2]]),np.ones((2,2),dtype=float)])
def test_analysis_masks_reject_wrong_shape_nonbinary_or_float(sdk,api,mask):
    with pytest.raises(ValueError,match='Mask'):
        if api=='burst':
            burst_metrics(sdk,*inputs(),delta_t_c=10,volts_per_dn=.001,valid_mask=mask)
        else:
            threshold_blind_pixels(sdk,np.ones((2,2)),np.ones((2,2)),response_min_dn=0,
                response_max_dn=2,noise_max_dn=2,valid_mask=mask)


def test_population_noise_and_spatial_rms_have_distinct_aggregations(sdk):
    frames=np.array([[[9,18]],[[11,22]]],dtype=np.uint16)
    result=frame_statistics(sdk,frames)
    np.testing.assert_array_equal(result.mean_map,[[10,20]])
    np.testing.assert_array_equal(result.noise_map,[[1,2]])
    assert result.temporal_noise_dn==1.5
    assert result.spatial_rms_dn==5.


def test_blind_wrappers_reject_mismatched_map_shapes(sdk):
    with pytest.raises(ValueError,match='shape'):
        threshold_blind_pixels(sdk,np.ones((2,2)),np.ones((2,3)),
            response_min_dn=0,response_max_dn=2,noise_max_dn=2)
    with pytest.raises(ValueError,match='shape'):
        noise3d_blind_pixels(sdk,np.ones((2,2)),np.full((2,3),2.),np.ones((2,2)),
            response_lower_mul=.5,response_upper_mul=1.5,noise_lower_mul=.5,noise_upper_mul=1.5,k_epsilon=0)


def test_noise3d_uses_explicit_blind_mask_with_row_and_column_evidence(sdk):
    frames=np.arange(18,dtype=np.uint16).reshape(3,2,3)
    mask=np.array([[1,0,0],[0,0,0]],dtype=np.uint8)
    result=noise3d(sdk,frames,blind_mask=mask)
    assert result.valid_pixel_count==5 and result.valid_sample_count==15
    assert result.global_mean_dn==pytest.approx(frames[:,mask==0].mean())


def test_noise3d_resolves_seven_components_of_an_additive_frame_stack(sdk):
    time = np.array([-2, 0, 2], dtype=np.int32)
    row = np.array([-3, 1, 2], dtype=np.int32)
    col = np.array([-4, -2, 2, 4], dtype=np.int32)
    frames = (100 + time[:, None, None] + row[None, :, None] + col[None, None, :]).astype(np.uint16)

    result = noise3d(sdk, frames)

    assert result.components_dn == pytest.approx({
        "t": time.std(ddof=1), "i": row.std(ddof=1), "j": col.std(ddof=1),
        "ij": 0, "ti": 0, "tj": 0, "tij": 0,
    }, abs=1e-12)
    assert result.global_mean_dn == 100
    assert result.valid_pixel_count == 12
    assert result.valid_sample_count == frames.size
