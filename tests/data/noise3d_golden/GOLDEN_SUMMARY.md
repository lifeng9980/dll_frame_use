# Golden values — noise3d_dn.cpp (independent executable reference)

Authority: `bin/golden_gen.exe`, built from the unmodified `ref/noise3d_dn.cpp`
(sha256 `823afb16…fcfb55`). Pure algorithm, no hardware, no Qt.

## Valid cases (full precision)

| case | T | rows | cols | DELTA_T | DELTA_I | DELTA_J | DELTA_IJ | DELTA_TI | DELTA_TJ | DELTA_TIJ | DELTA_TOTAL | DELTA_SYS |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| constant | 3 | 3 | 4 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| high_dn | 4 | 4 | 6 | 9.4590675192290146 | 6.1758096635178124 | 5.7628931536165062 | 0.55780041623131305 | 0.63574103742535504 | 0.64794826685603468 | 1.0754436049223692 | 12.771736166560833 | 1.2114950481600191 |
| lcg_noise_8x8 | 6 | 8 | 8 | 13.119800775250319 | 0.50004245896461696 | 7.8028639328208094 | 2.5823513096595239 | 3.618035009062849 | 2.2370499754436199 | 4.5353172645151156 | 16.691198617621442 | 5.2189693404262423 |
| mask_partial | 4 | 5 | 6 | 2.852496446945421 | 8.6088326734813467 | 5.8101535984828283 | 1.934891620480059 | 0.6429140485194752 | 0.67910770803727483 | 1.3365572089507489 | 11.06396571426813 | 2.3516357617203743 |
| nuc_mode | 4 | 5 | 6 | 2.4018896677522577 | 3.3303882206133313 | 1.621400750437278 | 1.1849858775418594 | 0.52546353676048074 | 0.57315790970058378 | 1.1289208710862206 | 4.7720829677027359 | 1.6366593607552311 |
| rowcol_components | 5 | 4 | 5 | 15.811388300841896 | 9.1287092917527684 | 15.811388300841896 | 1.8353258709644942 | 5.5059776128934823 | 4.8989794855663558 | 1.6080605044147394 | 25.3693398109905 | 2.4401392662080101 |
| single_row | 3 | 1 | 6 | 5 | 0 | 5.6124860801609122 | 0 | 0 | 0 | 0 | 7.5166481891864541 | 0 |
| sparse_row | 3 | 6 | 6 | 4 | 11.355085334904487 | 3.8544875241819208 | 1.0867014089483251 | 5.7443975510867285e-16 | 1.7030043793994541e-16 | 5.8788173312569329e-16 | 12.687630077727176 | 1.0867014089483251 |
| tiny_basic | 3 | 4 | 5 | 10 | 3.8729833462074157 | 11.003471674380268 | 0.66226617853252256 | 2.9012935790517533e-15 | 0.3227486121839514 | 1.2178057511186369 | 15.43056067984055 | 1.3862349507517471 |
| two_frames | 2 | 5 | 5 | 4.2426406871192848 | 6.324555320336759 | 4.7434164902525691 | 1.4433756729740645 | 0 | 0 | 2.4743582965269675 | 9.4183747171645891 | 2.8645736703609437 |

## Error cases

| case | status | message |
|---|---|---|
| err_empty_row | 6 | each row must contain at least one valid pixel |
| err_one_valid | 5 | at least two valid pixels are required |

## Case intent

- `constant`: 3x4, 3 frames, all samples equal. Every component is 0; hist min==max -> width 1.0 and all counts in bin 0.
- `high_dn`: 4x6, 4 frames, base 60000 with +/- small structure. Stresses cancellation in the computational std formula used by the C++ reference.
- `lcg_noise_8x8`: 8x8, 6 frames, deterministic LCG + mask. Realistic non-separable data to expose floating-point operation-order differences.
- `mask_partial`: 5x6, 4 frames, scattered blind pixels, ORG. Every row/col keeps >=1 valid.
- `nuc_mode`: 5x6, 4 frames, NUC mode: value = k*(org-b)+bAvg, low/high kMap and kMap diversity, plus outNucFrames clamping.
- `rowcol_components`: 4x5, 5 frames, no mask. Exact integer additive structure so each of the seven components has a closed-form value.
- `single_row`: 1x6, 3 frames, no mask. DELTA_I has n=1 and must be 0.0.
- `sparse_row`: 6x6, 3 frames. Row 2 keeps exactly one valid pixel; row means must use that single sample.
- `tiny_basic`: 4x5, 3 frames, no mask, ORG, hist 10. Hand-checkable small frame.
- `two_frames`: 5x5, exactly 2 frames (minimum). DELTA_T has n=2; non-separable data.
- `err_empty_row`: Every pixel of row 1 blinded: expect status 6 (EMPTY_ROW_OR_COLUMN).
- `err_one_valid`: Only one valid pixel: expect status 5 (NOT_ENOUGH_VALID_PIXELS).

## Closed form for `rowcol_components`

Data = 1000 + a_t + b_i + c_j + u_i·v_j + p_t·q_i + r_t·s_j + X_t·Y_i·Z_j with every
higher-order factor summing to zero, so the C++ decomposition recovers each term
exactly. `analytic_check.py` asserts these independently with a 1e-12 tolerance:

```
a_t=[10,-10,20,-20,0]  b_i=[5,-5,10,-10]  c_j=[0,10,-10,20,-20]
u_i=[2,-2,2,-2]  v_j=[1,-1,1,-1,0]  p_t=[3,-3,3,-3,0]  q_i=[2,-2,2,-2]
r_t=[3,-3,3,-3,0]  s_j=[2,-2,2,-2,0]  X_t=[1,-1,1,-1,0]  Y_i=[2,-2,2,-2]  Z_j=[1,-1,1,-1,0]

DELTA_T   = std(a_t,            ddof=1) = 15.811388300841896
DELTA_I   = std(b_i,            ddof=1) = 9.128709291752768
DELTA_J   = std(c_j,            ddof=1) = 15.811388300841896
DELTA_IJ  = std(u_i*v_j,        ddof=1) = 1.8353258709644942
DELTA_TI  = std(p_t*q_i,        ddof=1) = 5.505977612893482
DELTA_TJ  = std(r_t*s_j,        ddof=1) = 4.898979485566356
DELTA_TIJ = std(X_t*Y_i*Z_j,    ddof=1) = 1.6080605044147394
DELTA_TOTAL = sqrt(sum of squares of the seven) = 25.3693398109905
DELTA_SYS   = sqrt(DELTA_IJ^2 + DELTA_TIJ^2)    = 2.44013926620801
```

