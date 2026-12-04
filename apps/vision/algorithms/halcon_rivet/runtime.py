"""Python in-process bridge to the original HALCON 19.11 .NET interface."""
import os
from pathlib import Path

DEFAULT_ROOT = Path('D:/software/HALCON-19.11-Progress')


class Halcon1911:
    def __init__(self):
        root = Path(os.environ.get('HALCONROOT') or DEFAULT_ROOT)
        binary = root / 'bin' / 'x64-win64'
        assembly = root / 'bin' / 'dotnet35' / 'halcondotnet.dll'
        if not (binary / 'halcon.dll').is_file() or not assembly.is_file():
            raise OSError(f'找不到 HALCON 19.11 运行库，请设置 HALCONROOT：{root}')
        os.environ['HALCONROOT'] = str(root)
        os.environ['HALCONARCH'] = 'x64-win64'
        os.environ['PATH'] = str(binary) + os.pathsep + os.environ.get('PATH', '')
        # Keep the search-directory cookie alive for the lifetime of the runtime.
        self._dll_directory = os.add_dll_directory(str(binary))
        import clr
        clr.AddReference(str(assembly))
        from HalconDotNet import HImage, HShapeModel, HTuple, HOperatorSet
        from System import Array, Int32, IntPtr
        self.HImage, self.HShapeModel, self.HTuple = HImage, HShapeModel, HTuple
        self.operators = HOperatorSet
        self.Array, self.Int32, self.IntPtr = Array, Int32, IntPtr
        key = HTuple('version')
        try:
            version = HOperatorSet.GetSystem(key)
            try:
                self.version = version.S
            finally:
                version.Dispose()
        finally:
            key.Dispose()
        if self.version != '19.11':
            raise OSError(f'原算法要求 HALCON 19.11，实际加载 {self.version}')

    def set_system(self, name, value):
        key, val = self.HTuple(name), self.HTuple(value)
        try:
            self.operators.SetSystem(key, val)
        finally:
            key.Dispose()
            val.Dispose()

    def read_shape_model(self, path):
        model = self.HShapeModel()
        try:
            model.ReadShapeModel(path)
            return model
        except Exception:
            model.Dispose()
            raise

    def clear_shape_model(self, model):
        model.Dispose()

    def himage_from_numpy_array(self, array):
        image = self.HImage()
        try:
            # GenImage1 copies the pixel buffer; no borrowed numpy memory remains.
            image.GenImage1('byte', array.shape[1], array.shape[0], self.IntPtr(array.ctypes.data))
            return image
        except Exception:
            image.Dispose()
            raise

    def find_aniso_shape_model(self, image, model, angle_start, angle_extent,
                              scale_rmin, scale_rmax, scale_cmin, scale_cmax,
                              min_score, num_matches, max_overlap, sub_pixel,
                              num_levels, greediness):
        score = self.HTuple(min_score)
        subpixel = self.HTuple(sub_pixel)
        levels = self.HTuple(self.Array[self.Int32](num_levels))
        outputs = ()
        try:
            outputs = image.FindAnisoShapeModel(
                model, angle_start, angle_extent, scale_rmin, scale_rmax,
                scale_cmin, scale_cmax, score, num_matches, max_overlap,
                subpixel, levels, greediness)
            return tuple([float(value) for value in output.ToDArr()] for output in outputs)
        finally:
            for output in outputs:
                output.Dispose()
            score.Dispose()
            subpixel.Dispose()
            levels.Dispose()

    def clear_image(self, image):
        image.Dispose()
