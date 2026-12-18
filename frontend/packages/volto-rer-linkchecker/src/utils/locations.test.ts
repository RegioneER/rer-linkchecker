import { describe, expect, it } from 'vitest';
import { locationParts } from './locations';

const blocksConfig = { slate: { title: 'Text' }, teaser: { title: 'Teaser' } };

describe('locationParts', () => {
  it('names the field of a link outside blocks', () => {
    expect(
      locationParts(
        { field: 'description', field_title: 'Descrizione', block_type: null },
        blocksConfig,
      ),
    ).toEqual({ field: 'Descrizione' });
  });

  it('names only the block for the blocks of the page', () => {
    expect(
      locationParts(
        { field: 'blocks', field_title: 'Blocks', block_type: 'teaser' },
        blocksConfig,
      ),
    ).toEqual({ blockType: 'teaser', blockTitle: 'Teaser' });
  });

  it('names both for the blocks of another field', () => {
    expect(
      locationParts(
        { field: 'testata', field_title: 'Testata', block_type: 'slate' },
        blocksConfig,
      ),
    ).toEqual({ field: 'Testata', blockType: 'slate', blockTitle: 'Text' });
  });

  it('falls back to the type of a block the site no longer has', () => {
    expect(
      locationParts(
        { field: 'blocks', field_title: 'Blocks', block_type: 'oldBlock' },
        blocksConfig,
      ),
    ).toEqual({ blockType: 'oldBlock', blockTitle: 'oldBlock' });
  });
});
