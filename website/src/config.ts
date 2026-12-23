export const REPO = 'https://github.com/Yazeedx0/usagegate';
const BRANCH = 'development';

/** Link to a file in the repository. scripts/check-links.mjs verifies every path exists. */
export const doc = (path: string): string => `${REPO}/blob/${BRANCH}/${path}`;
