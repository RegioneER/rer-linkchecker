/**
 * Where a link is in its page, as the endpoint describes it.
 *
 * The backend knows the field (and its title) and the type of the block
 * holding the link; the title an editor knows the block by is Volto's, so it
 * is looked up here.
 */

/** One place of a page a link is in. */
export type LinkLocation = {
  field: string;
  field_title: string;
  /** The @type of the innermost block, null outside blocks. */
  block_type: string | null;
};

/** What a location reads as, before translation. */
export type LocationParts = {
  /** The field title, when it adds something: not for the page blocks. */
  field?: string;
  /** The block type, when the link is in a block. */
  blockType?: string;
  /** The block title as the block chooser shows it, its type for a block the
   * site no longer has. */
  blockTitle?: string;
};

/** The field holding the blocks of the page: no title worth showing. */
const BLOCKS_FIELD = 'blocks';

type BlocksConfig = Record<string, { title?: string } | undefined>;

export function locationParts(
  location: LinkLocation,
  blocksConfig: BlocksConfig = {},
): LocationParts {
  if (!location.block_type) {
    return { field: location.field_title || location.field };
  }
  const blockType = location.block_type;
  const parts: LocationParts = {
    blockType,
    blockTitle: blocksConfig[blockType]?.title || blockType,
  };
  if (location.field !== BLOCKS_FIELD) {
    parts.field = location.field_title || location.field;
  }
  return parts;
}
