"""Single-band choice and contact splitting without external images or model weights."""
import numpy as np
import pytest
from scipy import ndimage as ndi

from spectrumagent.annotation import schemes, spectral_index as si


class Cube:
    def __init__(self, *planes):
        self.values = np.stack(planes, axis=-1).astype(np.float32)
        self.shape = self.values.shape
        self.dtype = self.values.dtype
        self.metadata = {}

    def read_subimage(self, ys, xs, indices):
        return self.values[np.ix_(ys, xs, indices)]


def check():
    pass


@pytest.mark.parametrize('dark', [False, True])
def test_prefers_clean_separation_to_texture_and_blur(dark):
    truth = np.zeros((120, 150), bool)
    truth[25:93, 38:116] = True
    signal = (1.0 - truth) if dark else truth.astype(float)
    rng = np.random.default_rng(32)
    cube = Cube(ndi.gaussian_filter(signal, 5), rng.random(truth.shape),
                .1 + .55 * signal, np.full(truth.shape, np.nan))
    result = si.screen_single(cube, si.ScreenParameters(), [0, 1, 2, 3], check)
    assert result.evidence['indices'] == [2]
    assert result.evidence['screen_version'] == '2'
    assert result.evidence['polarity'] == ('dark' if dark else 'bright')
    np.testing.assert_array_equal(result.selected, truth)
    assert si.screen_single(cube, si.ScreenParameters(), [3], check) is None
    assert si.screen_single(cube, si.ScreenParameters(), [0, 3], check).evidence['indices'] == [0]


def test_no_fabricated_region_on_blank_frame():
    cube = Cube(np.zeros((74, 92)))
    assert si.screen_single(cube, si.ScreenParameters(), [0], check) is None


def test_contact_split_preserves_pixels_and_single_object_mode():
    y, x = np.indices((260, 320))
    centers = np.zeros(y.shape, bool)
    centers[50:213:18, 60:259:18] = True
    distance = ndi.distance_transform_edt(~centers)
    target = distance < 9.7
    signal = np.where(target, 1 - distance / 20, .05).astype(np.float32)
    proposal = si.Proposal(signal, np.ones_like(target), target, None, {'screen_version':'2'})
    parts = si.segment(proposal, si.ComponentParameters(min_area=16), check)
    assert len(parts.component_ids) == centers.sum()
    assert np.unique(parts.labels[centers]).size == centers.sum()
    np.testing.assert_array_equal(np.isin(parts.labels, parts.component_ids), target)
    largest = si.segment(proposal, si.ComponentParameters(components='largest'), check)
    assert len(largest.component_ids) == 1
    proposal.evidence = {'screen_version':'1'}
    assert len(si.segment(proposal, si.ComponentParameters(), check).component_ids) == 1


def test_solid_textured_object_is_not_cut_and_old_plans_remain_versioned():
    target = np.zeros((100, 120), bool)
    target[20:80, 20:90] = True
    signal = np.random.default_rng(7).random(target.shape) * target
    proposal = si.Proposal(signal, np.ones_like(target), target, None, {'screen_version':'2'})
    assert len(si.segment(proposal, si.ComponentParameters(), check).component_ids) == 1
    plan = schemes.screened('folder_spectral')
    assert plan['steps'][0]['version'] == '2'
    key = schemes.geometry(plan)
    plan['steps'][0]['version'] = '1'
    assert schemes.geometry(plan) != key
    assert ('auto_single_threshold','1') in schemes.REGISTRY
