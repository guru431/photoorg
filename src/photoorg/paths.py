r"""Работа с путями: одна из двух реализаций, выбранная по платформе.

Выбор делается один раз, здесь, а не условием `if os.name == "nt"` в каждой
функции. Условие, размазанное по коду, перестают замечать: две платформенные
ветки в одном теле выглядят как одна функция, и правку вносят только в ту, на
которой работают.

Реализации (`_paths_nt`, `_paths_posix`) импортируются обе и на любой системе:
каждая работает через явные `ntpath`/`posixpath` и обращается к системным
вызовам только внутри функций. Поэтому правила чужой платформы проверяются
тестами здесь же, а не обнаруживаются на сервере.
"""

from __future__ import annotations

import os

from . import _paths_nt, _paths_posix

_impl = _paths_nt if os.name == "nt" else _paths_posix

EXTENDED_PREFIX = _paths_nt.EXTENDED_PREFIX
UNC_PREFIX = _paths_nt.UNC_PREFIX

strip_extended = _impl.strip_extended
shape_component = _impl.shape_component
normalize = _impl.normalize
extended = _impl.extended
is_unc = _impl.is_unc
is_mount_point = _impl.is_mount_point
resolve_drive = _impl.resolve_drive
volume_id = _impl.volume_id
host_of = _impl.host_of
is_within = _impl.is_within
same_path = _impl.same_path
path_key = _impl.path_key
network_filesystem = _impl.network_filesystem
case_sensitive = _impl.case_sensitive
same_source = _impl.same_source
