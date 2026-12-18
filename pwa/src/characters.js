export const DEFAULT_CHARACTERS = [
  {
    id: 'belfast',
    display_name: '贝尔法斯特',
    english_name: 'Belfast',
    faction: '皇家',
    faction_code: 'HMS',
    monogram: '贝',
    accent_from: '#2b5fb8',
    accent_to: '#5386e4',
    avatar_url: '/avatars/belfast',
  },
  {
    id: 'enterprise',
    display_name: '企业',
    english_name: 'Enterprise',
    faction: '白鹰',
    faction_code: 'USS',
    monogram: '企',
    accent_from: '#1e4273',
    accent_to: '#3c77c4',
    avatar_url: '/avatars/enterprise',
  },
  {
    id: 'ulrich',
    display_name: '乌尔里希·冯·胡滕',
    english_name: 'Ulrich von Hutten',
    faction: '铁血',
    faction_code: 'KMS',
    monogram: '胡',
    accent_from: '#3b2438',
    accent_to: '#8d2d45',
    avatar_url: '/avatars/ulrich',
  },
  {
    id: 'kearsarge',
    display_name: '奇尔沙治',
    english_name: 'Kearsarge',
    faction: '白鹰',
    faction_code: 'USS',
    monogram: '奇',
    accent_from: '#1f5e73',
    accent_to: '#39a3b8',
    avatar_url: '/avatars/kearsarge',
  },
  {
    id: 'moskva',
    display_name: '莫斯科',
    english_name: 'Moskva',
    faction: '北方联合',
    faction_code: 'SN',
    monogram: '莫',
    accent_from: '#4b5c78',
    accent_to: '#7c96b8',
    avatar_url: '/avatars/moskva',
  },
];

const FACTION_PALETTE = {
  皇家: ['#2b5fb8', '#5386e4', 'HMS'],
  白鹰: ['#1e4273', '#3c77c4', 'USS'],
  铁血: ['#3b2438', '#8d2d45', 'KMS'],
  北方联合: ['#4b5c78', '#7c96b8', 'SN'],
  重樱: ['#8c2f4f', '#d4617e', 'IJN'],
};

const DEFAULT_BY_ID = new Map(DEFAULT_CHARACTERS.map((item) => [item.id, item]));

export function normalizeCharacter(raw) {
  const id = String(raw?.id || raw?.character_id || '').trim();
  const preset = DEFAULT_BY_ID.get(id);
  const displayName = String(raw?.display_name || raw?.name || preset?.display_name || id || '舰娘');
  const faction = String(raw?.faction || preset?.faction || '港区');
  const palette = FACTION_PALETTE[faction] || ['#2b4c7e', '#4c78b8', 'AZ'];
  const monogram = String(raw?.monogram || preset?.monogram || displayName.slice(0, 1) || '?');
  const accentFrom = String(
    raw?.accent_from || raw?.accent_color || preset?.accent_from || palette[0]
  );
  const accentTo = String(
    raw?.accent_to || preset?.accent_to || raw?.accent_color || palette[1]
  );
  const hasAvatar = raw?.has_avatar === undefined ? true : Boolean(raw.has_avatar);
  const defaultAvatarUrl =
    raw?.avatar_url !== undefined
      ? raw.avatar_url
      : preset?.avatar_url || `/api/v1/characters/${encodeURIComponent(id)}/avatar`;

  return {
    id,
    display_name: displayName,
    english_name: String(raw?.english_name || preset?.english_name || ''),
    faction,
    faction_code: String(raw?.faction_code || preset?.faction_code || palette[2]),
    monogram,
    accent_from: accentFrom,
    accent_to: accentTo,
    avatar_url: hasAvatar ? defaultAvatarUrl : null,
  };
}

export function resolveAvatarUrl(baseUrl, avatarPath) {
  if (!avatarPath) return null;
  if (/^https?:\/\//i.test(avatarPath)) return avatarPath;
  const trimmedBase = String(baseUrl || '').replace(/\/+$/, '');
  if (!trimmedBase) return avatarPath;
  return avatarPath.startsWith('/') ? `${trimmedBase}${avatarPath}` : `${trimmedBase}/${avatarPath}`;
}
