import type { ReactNode } from "react";
import { ingredientIcon } from "./ingredients";
import { scaled } from "./kitchen";
import { seasoningTray, type SeasoningPart } from "./seasonings";
import type { Recipe } from "./sync";
import icons from "./seasoning-icons.svg?no-inline";
import "./supplies.css";

// Only shorten a single approximate measure. Keep the verbatim value in the review and title.
export function readingAmount(amount: string): string {
  const match = /^(?:大概|大约|差不多)(?:就是放个|就是个|就是|这里有个|搁了有|放个|倒个|有|是|的话就是)?((?:\d+(?:\.\d+)?|[一二三四五六七八九十百千万半两]+)(?:千克|公斤|克|斤|两|毫升|升|kg|g|ml|小勺|大勺|勺半|勺))(?:左右|的样子)?$/i.exec(amount);
  return match ? `约${match[1]}` : amount;
}

type Props = {
  recipe: Recipe;
  multiplier?: number;
  pending?: Set<string>;
  editAmount?: (field: string) => void;
};

export function RecipeSupplies({ recipe, multiplier = 1, pending, editAmount }: Props) {
  const groups = seasoningTray(recipe.seasonings || []);
  const notes = [...(recipe.ingredients || []), ...(recipe.seasonings || [])].filter(item => item.note);
  const measure = (raw?: string) => {
    if (!raw) return null;
    const adjusted = scaled(raw, multiplier);
    const amount = recipe.reading_suggestion ? readingAmount(adjusted) : adjusted;
    return <b title={amount === raw ? undefined : raw}>{amount}{multiplier !== 1 && adjusted === raw && <small> 原方</small>}</b>;
  };
  const check = (key: string) => pending?.has(key) && <small className="needsCheck">待核对</small>;
  function editable(className: string, section: "ingredients" | "seasonings", index: number, content: ReactNode) {
    if (!editAmount) return <span className={className}>{content}</span>;
    const item = recipe[section]![index];
    const label = [`修改${item.name || "用料"}用量`, item.stage, item.amount, pending?.has(section + ":" + index) && "待核对"]
      .filter(Boolean).join("，");
    return <button type="button" className={className} aria-label={label}
      onClick={() => editAmount(section + index)}>{content}</button>;
  }
  function portion({ item, index, label }: SeasoningPart, position: number) {
    return <>
      <span>{label || `第${position + 1}项`}</span>{measure(item.amount)}{check(`seasonings:${index}`)}
    </>;
  }
  return <div className="recipeSupplies">
    {!!recipe.ingredients?.length && <div className="mainIngredients">
      <h3 aria-label="主要食材">食材</h3>
      <ul>{recipe.ingredients.map((item, index) => {
        const name = item.name || "未命名用料";
        const icon = ingredientIcon(name);
        return <li key={index}>
          {editable("ingredientPortion", "ingredients", index, <>
            {icon && <svg className="ingredientIcon" width="22" height="22" viewBox="0 0 48 48" aria-hidden="true" focusable="false">
              <use href={icon}/>
            </svg>}
            <span>{name}{check(`ingredients:${index}`)}
              {item.stage && <small className="ingredientNote">{item.stage}</small>}
              {measure(item.amount)}
            </span>
          </>)}
        </li>;
      })}</ul>
    </div>}
    {!!groups.length && <div className="seasoningTray">
      <h3>调料 <small>{groups.length} 种</small></h3>
      <ul>{groups.map(({ name, icon, parts }) => {
        const first = parts[0];
        const wide = name.length > 4 || parts.some(({ item, label }) =>
          label.length > 5 || (item.amount?.length || 0) > 7 || (label.length + (item.amount?.length || 0) > 8));
        const heading = <>
          <svg className="seasoningIcon" width="38" height="38" viewBox="0 0 48 48" aria-hidden="true" focusable="false">
            <use href={icons + "#" + icon}/>
          </svg>
          <span className="seasoningName">{name}{parts.length === 1 && check(`seasonings:${first.index}`)}</span>
        </>;
        return <li key={first.index} className={wide ? "wideSeasoning" : undefined}>
          {parts.length === 1
            ? editable("seasoningItem", "seasonings", first.index, <>
              {heading}
              {(first.label || first.item.amount) && <span className="seasoningPortion">
                {first.label && <span>{first.label}</span>}{measure(first.item.amount)}
              </span>}
            </>)
            : <div className="seasoningItem">{heading}
              {parts.map((part, i) => <span key={part.index} className="splitPortion">
                {editable("seasoningPortion", "seasonings", part.index, portion(part, i))}
              </span>)}
            </div>}
        </li>;
      })}</ul>
    </div>}
    {!!notes.length && <div className="supplyNotes">
      {notes.map((item,index) => <p key={index}><strong>{item.name}</strong> {[item.stage,item.note].filter(Boolean).join(" · ")}</p>)}
    </div>}
  </div>;
}
