import pkg from '../../package.json';

export const BRAND = Object.freeze({
  appName: 'LocWarp',
  edition: 'KX 特製版本',
  shortEdition: 'KX',
  repository: 'meteorcyclops/locwarp-kx',
  repositoryUrl: 'https://github.com/meteorcyclops/locwarp-kx',
  releasesUrl: 'https://github.com/meteorcyclops/locwarp-kx/releases',
  version: (pkg as { version: string }).version,
});

