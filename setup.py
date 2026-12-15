# Classic setup: Frappe v13 benches run older pip / setuptools that can't read
# project metadata from pyproject.toml, so it all lives here.
import re

from setuptools import find_packages, setup

with open("einvoice_erpgulf/__init__.py") as f:
	version = re.search(r'__version__\s*=\s*"([^"]+)"', f.read()).group(1)

with open("requirements.txt") as f:
	install_requires = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]

setup(
	name="einvoice_erpgulf",
	version=version,
	description="Peppol / provider-based e-invoicing for ERPNext by ERPGulf.com",
	author="erpgulf.com",
	author_email="support@erpgulf.com",
	packages=find_packages(),
	zip_safe=False,
	include_package_data=True,
	install_requires=install_requires,
	python_requires=">=3.8",
)
