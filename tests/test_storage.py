from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pytest
import tifffile

from irworkbench.storage import dataset_keys, load_dataset


@pytest.mark.parametrize(("data_type", "dtype", "high"), [("u16", "<u2", 50000), ("u32", "<u4", 2**28)])
def test_raw_preserves_shape_and_unsigned_pixel_values(tmp_path, data_type, dtype, high):
    data = np.array([0, 1, 2, 3, high, high + 1, high + 2, high + 3], dtype=dtype).reshape(2, 2, 2)
    path = tmp_path / "infrared frames.raw"
    path.write_bytes(data.tobytes())

    loaded = load_dataset(path, width=2, height=2, data_type=data_type)

    assert loaded.dtype == data.dtype
    np.testing.assert_array_equal(loaded, data)


def test_raw_requires_geometry_and_an_integral_number_of_frames(tmp_path):
    path = tmp_path / "truncated.raw"
    path.write_bytes(bytes(7))

    with pytest.raises(ValueError, match="width and height"):
        load_dataset(path)
    with pytest.raises(ValueError, match="whole frame"):
        load_dataset(path, width=2, height=2)


def test_tiff_opens_grayscale_stacks_with_original_dtype(tmp_path):
    data = np.arange(72, dtype=np.uint16).reshape(3, 4, 6)
    path = tmp_path / "stack.tiff"
    tifffile.imwrite(path, data, photometric="minisblack")

    loaded = load_dataset(path)

    assert loaded.dtype == np.uint16
    np.testing.assert_array_equal(loaded, data)


def test_tiff_rejects_color_instead_of_reading_channels_as_frames(tmp_path):
    path = tmp_path / "rgb.tif"
    tifffile.imwrite(path, np.zeros((8, 9, 3), dtype=np.uint8), photometric="rgb")

    with pytest.raises(ValueError, match="grayscale"):
        load_dataset(path)


def test_npz_lists_images_and_requires_selection_when_more_than_one(tmp_path):
    mean = np.arange(6, dtype=np.float32).reshape(2, 3)
    mask = mean > 0
    path = tmp_path / "analysis.npz"
    np.savez_compressed(path, mean=mean, mask=mask, meta_json="{}", unsafe=np.array([{}], dtype=object))

    assert dataset_keys(path) == ("mean", "mask")
    with pytest.raises(ValueError, match="Choose"):
        load_dataset(path)
    with pytest.raises(ValueError):
        load_dataset(path, key="unsafe")
    np.testing.assert_array_equal(load_dataset(path, key="mean"), mean)
    assert load_dataset(path, key="mask").dtype == np.bool_


def test_npz_loads_the_only_image_without_an_explicit_selection(tmp_path):
    path = Path(tmp_path, "single.npz")
    image = np.arange(8).reshape(2, 4)
    np.savez(path, image=image, tag="fixture")

    np.testing.assert_array_equal(load_dataset(path), image)


def test_npz_keys_resolve_to_their_exact_members(tmp_path):
    path = tmp_path / "two-images.npz"
    image = np.arange(6).reshape(2, 3)
    alternate = image + 10
    np.savez(path, image=image, **{"image.npy": alternate})

    assert dataset_keys(path) == ("image", "image.npy")
    np.testing.assert_array_equal(load_dataset(path, key="image"), image)
    np.testing.assert_array_equal(load_dataset(path, key="image.npy"), alternate)


def test_npz_rejects_duplicate_members_even_with_an_explicit_key(tmp_path):
    path = tmp_path / "duplicate.npz"
    np.savez(path, image=np.ones((2, 2)))
    with ZipFile(path, "a") as archive:
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("image.npy", archive.read("image.npy"))

    with pytest.raises(ValueError, match="duplicate"):
        dataset_keys(path)
    with pytest.raises(ValueError, match="duplicate"):
        load_dataset(path, key="image")
