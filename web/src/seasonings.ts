import type { Recipe } from "./sync";

// Aliases choose only the illustration. They must never combine ingredients or change the recipe text.
export const illustrations = {
  salt: "盐 食盐 食用盐 精盐 细盐 海盐 粗盐 低钠盐",
  sugar: "糖 白糖 白砂糖 砂糖 绵白糖 细砂糖 糖粉 白沙糖",
  rock: "冰糖 黄冰糖 碎冰糖 冰糖碎 老冰糖",
  honey: "蜂蜜 蜂蜜水",
  caramel: "糖色 嫩糖色 糖色汁",
  msg: "味精 味粉",
  chicken: "鸡精 鸡粉 鸡精粉 鸡味精",
  beef: "牛肉粉 牛肉调味粉 牛肉精粉",
  soy: "生抽 生抽酱油 薄盐生抽 头抽 鲜味生抽",
  dark: "老抽 老抽酱油 冰糖老抽 草菇老抽 红烧酱油",
  soybase: "酱油 黄豆酱油 味极鲜 味极鲜酱油 蒸鱼豉油 豉油 鲜酱油 海鲜酱油",
  oyster: "蚝油",
  vinegar: "醋 晒醋 陈醋 老陈醋 香醋 米醋 镇江香醋 山西陈醋 保宁醋 浙醋 红醋 苹果醋 黑醋",
  whitevinegar: "白醋 白米醋 9度白醋 9°白醋",
  oil: "油 食用油 植物油 素油 菜籽油 熟菜籽油 菜油 底油 明油 炸油 热油 冷油 凉油 花生油 色拉油 玉米油 橄榄油 大豆油 豆油 宽油 葱油 调和油 炸制用油 炸用油",
  sesame: "香油 芝麻香油 芝麻油 小磨香油 麻油 小磨麻油",
  chiliOil: "红油 辣椒油 香辣红油 红油辣椒 油泼辣子 辣油",
  pepperOil: "花椒油 藤椒油 青花椒油 麻椒油",
  lard: "猪油 熟猪油 大油 猪大油 猪板油",
  butter: "黄油 无盐黄油 有盐黄油",
  wine: "黄酒 花雕酒 绍兴黄酒 花雕 绍酒",
  cookwine: "料酒 料酒或黄酒 黄酒或料酒 料酒/黄酒 烹饪料酒",
  liquor: "白酒 高度白酒 米酒 广东米酒 玫瑰酒 高度酒 酒",
  beer: "啤酒",
  water: "水 清水 开水 热水 温水 凉水 冷水 冰水 纯净水 矿泉水 沸水 凉白开 温开水",
  broth: "高汤 清汤 鸡汤 骨汤 鲜汤 上汤 原汤",
  pepper: "白胡椒粉 白胡椒面",
  mill: "胡椒粉 胡椒面 胡椒 黑胡椒 黑胡椒粉 黑胡椒碎 白胡椒 白胡椒粒 黑胡椒粒 胡椒粒",
  bay: "香叶 月桂叶 桂叶",
  star: "八角 大料 八角茴香 大茴香 大料瓣 八角瓣",
  bark: "桂皮 肉桂",
  clove: "丁香 公丁香 母丁香 丁香粒",
  peel: "陈皮 广陈皮 新会陈皮 干橘皮 干桔皮 老陈皮",
  sichuan: "花椒 花椒粒 红花椒 干花椒 红花椒粒 大红袍花椒",
  greenPepper: "青花椒 藤椒 麻椒 鲜青花椒 青花椒粒 鲜花椒 绿花椒",
  fennel: "小茴香 孜然 孜然粒 茴香籽 小茴香籽 孜然籽",
  root: "白芷 白芷片 甘草 良姜 山奈 三奈 沙姜片",
  pods: "草果 肉蔻 肉豆蔻 白蔻 白豆蔻 豆蔻 砂仁",
  pepperDust: "花椒面 花椒粉 五香粉 十三香 十三香粉 孜然粉 沙姜粉 椒盐 烧烤料 香料粉 八角粉 十三香或五香粉 五香粉或十三香",
  chilipepper: "干辣椒 干辣椒段 干辣椒节 干红辣椒 辣椒段 辣椒 干辣椒丝 小米辣 小米椒 干红椒",
  pickledChili: "泡椒 泡辣椒 泡红椒 泡红辣椒 泡椒末 泡椒碎 泡椒段 泡小米辣 野山椒",
  chiliDust: "辣椒面 辣椒粉 细辣椒面 粗辣椒面 细辣椒粉 粗辣椒粉 干辣椒面 辣椒碎 辣椒片",
  onion: "葱 大葱 小葱 香葱 葱段 葱花 葱白 小葱段 大葱段 香葱段 大葱白 葱丝 青葱",
  garlic: "蒜 大蒜 蒜末 蒜蓉 蒜片 蒜泥 蒜瓣 蒜粒 蒜头 蒜子 大蒜头 蒜米",
  ginger: "姜 姜片 生姜 生姜片 姜丝 姜末 姜粒 生姜末 姜泥 生姜泥 老姜",
  scallionGinger: "葱姜 姜葱 葱、姜 葱姜末 葱姜丝 葱姜片 葱段姜片",
  infusedWater: "葱姜水 姜葱水 葱姜汁 姜葱汁 葱姜酒水 姜葱酒水",
  cilantro: "香菜 芫荽 香菜叶 香菜段 香菜末 香菜碎 香菜梗 香菜根",
  seeds: "芝麻 熟芝麻 白芝麻 熟白芝麻 炒熟的白芝麻",
  corn: "玉米淀粉 玉米生粉",
  starch: "淀粉 生粉 干淀粉 红薯淀粉 土豆淀粉 马铃薯淀粉 绿豆淀粉 豌豆淀粉 地瓜粉 干生粉",
  slurry: "水淀粉 淀粉水 湿淀粉 玉米水淀粉 土豆水淀粉 水豆粉 芡汁",
  soda: "小苏打 食用小苏打 苏打粉",
  baking: "泡打粉 无铝泡打粉 双效泡打粉",
  bean: "豆瓣酱 郫县豆瓣酱 郫县豆瓣 红油豆瓣酱 红油豆瓣 豆瓣 辣豆瓣酱",
  beans: "豆豉 干豆豉 黑豆豉 永川豆豉",
  wheat: "甜面酱 黄豆酱 黄酱 干黄酱 大酱 甜酱",
  curd: "红腐乳汁 腐乳汁 南乳汁",
  tomato: "番茄酱 番茄沙司 西红柿酱",
  hotpot: "火锅底料 牛油火锅底料 麻辣火锅底料 麻辣底料",
  ribsauce: "排骨酱", sea: "海鲜酱", chuhou: "柱侯酱",
};

export function indexIllustrations(names: Record<string, string>): ReadonlyMap<string, string> {
  return new Map(Object.entries(names).flatMap(([icon, words]) =>
    words.split(" ").map(word => [word, icon] as const)));
}

export const seasoningSymbols = indexIllustrations(illustrations);

type Item = NonNullable<Recipe["seasonings"]>[number];
export type SeasoningPart = { item: Item; index: number; label: string };
type Seasoning = { name: string; icon: string; parts: SeasoningPart[] };

/** Collect uses by exact printed name. Every portion keeps its own qualifiers, review and edit index. */
export function seasoningTray(items: Item[]): Seasoning[] {
  const groups = new Map<string | number, Seasoning>();
  items.forEach((item, index) => {
    const full = item.name?.trim() || "";
    const match = /^([^（）()]+)[（(]([^（）()]+)[）)]$/.exec(full);
    const name = match?.[1].trim() || full;
    const label = [...new Set([match?.[2].trim(), item.stage?.trim()].filter(Boolean))].join(" · ");
    const key = name || index;
    const group: Seasoning = groups.get(key) || {
      name: name || "未命名调料", icon: seasoningSymbols.get(name) || "other", parts: [],
    };
    group.parts.push({ item, index, label });
    groups.set(key, group);
  });
  return [...groups.values()];
}
