/**
 * Decides which inputs and buttons only look something up, such as dates and filters, and which are
 * hard to take back, such as "Buy". The first kind never needs a 👍, so whatever isn't clearly routine
 * must return false there. A page chooses its own wording, so this keeps the bot from doing something
 * by accident. It can't stop a page that means to trick it.
 */

export interface FieldFacts {
  /** The control's `type`, such as "date", "select-one" or "textarea". */
  type: string;
  /** What names the field for a visitor. */
  names: string[];
  /** Its `id` and `name` attributes. */
  hint: string;
  isSensitive: boolean;
}

export interface FormFacts {
  /** Submits with GET, also through each of its buttons. */
  isGet: boolean;
  fields: FieldFacts[];
  /** The names of each button that submits it. */
  buttons: string[][];
}

/** "Datum příjezdu" and "checkIn_date" become "datum prijezdu" and "check in date". */
const normalize = (text: string) => text
  .replace(/(\p{Ll})(\p{Lu})/gu, "$1 $2")
  .normalize("NFKD")
  .replace(/\p{M}/gu, "")
  .toLowerCase()
  .replace(/[^\p{L}\p{N}]+/gu, " ")
  .trim();

const words = (...patterns: string[]) => new RegExp(`\\b(${patterns.join("|")})\\b`);

/** Stays, travel dates, party size, sorting and price ranges, in English, Czech, German and Portuguese. */
const FILTER = words(
  "move ?(in|out)", "check ?(in|out)", "arrival", "departure", "pick ?up", "drop ?off", "return date", "travel dates?",
  "stay", "nights?", "guests?", "adults?", "children", "kids", "infants", "travell?ers?", "passengers?", "availab(le|ility)",
  "sort", "order by", "filters?", "bedrooms?", "radius", "per page", "budget",
  "price (from|to|min|max|range)", "(min|max)(imum)? (price|rent|size|area|beds?|rooms?)",
  "prijezdu?", "odjezdu?", "nastupu?", "pobytu?", "noci", "hostu", "hoste", "dospel[iy]ch", "dospeli", "deti", "razeni", "cena (od|do)",
  "anreise", "abreise", "einzug", "gaste", "nachte", "erwachsene", "sortier\\w*",
  "data de (entrada|saida)", "hospedes", "noites", "adultos", "criancas", "ordenar",
);

/** Personal data, money, messages and consent. One such field makes its whole form more than a filter. */
const PROTECTED = words(
  "birth\\w*", "born", "dob", "bday", "narozen\\w*", "geburt\\w*", "nasciment\\w*",
  "passport", "pasu", "identity", "id (card|number)", "ssn", "social security", "tax",
  "iban", "swift", "account", "cvv", "cvc", "credit", "debit", "card ?(number|holder)", "expir\\w*",
  "pay", "payments?", "platb\\w*", "zahlung\\w*", "pagamento", "deposit", "donat\\w*", "tip", "bid", "amount", "castka", "betrag",
  "name", "surname", "jmeno", "prijmeni", "nome", "e ?mail", "phone", "mobile", "telefon\\w*", "address", "adres\\w*", "endereco",
  "messages?", "comments?", "notes?", "questions?", "zprav[ay]", "password", "heslo", "passcode", "pin", "otp",
  "coupon", "voucher", "promo", "signature", "agree", "terms", "consent", "souhlas\\w*", "subscribe", "newsletter",
);

/** Buying, booking, sending, deleting and the like, in English, Czech and German. */
const CONSEQUENTIAL = words(
  "buy", "order", "purchase", "check ?out", "pay", "payments?", "donate", "bid", "transfer", "withdraw",
  "book", "booking", "reserve", "send", "publish", "submit", "confirm", "delete", "remove", "erase", "destroy", "purge", "drop", "cancel", "terminate",
  "subscribe", "unsubscribe", "sign ?up", "register", "apply now", "merge", "deploy",
  "koupit", "objednat", "zaplatit", "platba", "prispet", "rezervovat", "odeslat", "poslat", "publikovat", "potvrdit", "smazat", "odstranit", "zrusit",
  "prihlasit k odberu", "odhlasit odber", "registrovat", "vytvorit ucet",
  "kaufen", "bestellen", "bezahlen", "buchen", "reservieren", "senden", "absenden", "bestatigen", "loschen", "stornieren", "abonnieren", "registrieren",
);

/** Tells whether a button, address or tool names something that's hard to take back. */
export const isConsequential = (texts: string[]) => texts.some((text) => CONSEQUENTIAL.test(normalize(text)));

/** What a day in a calendar must not say. */
const COMMITS = words(
  "book", "booking", "reserv\\w*", "rezerv\\w*", "buy", "order", "purchase", "confirm", "submit", "send", "request", "cancel", "delete", "remove",
);

/** The whole name of a button. "Apply", "Update" and "Check in" alone can mean something else entirely. */
const LOOKUP_OBJECT = "(for|all|the|\\d+|available|availability|dates?|prices?|rates?|results?|rooms?|hotels?|homes?|properties|apartments?|flats?|stays?|listings?|flights?|trains?|cars?|filters?"
  + "|dostupnost|terminy|vysledky|pokoje|filtry|verfugbarkeit|ergebnisse|disponibilidade|resultados|quartos)";
const LOOKUP_BUTTON = new RegExp([
  `^(search|find|filter|hledat|vyhledat|filtrovat|suchen|pesquisar|procurar)( ${LOOKUP_OBJECT})*$`,
  `^(show|see|view|check|apply|update|clear|reset|zobrazit|overit|pouzit|anzeigen|prufen|ver|verificar)( ${LOOKUP_OBJECT})+$`,
  "^(go to )?(the )?(next|previous|prev) month$",
  "^(dalsi|predchozi) mesic$",
].join("|"));

/** Their values can't be anything but dates, numbers and options that the page offers. */
const STRICT_TYPES = ["date", "month", "week", "datetime-local", "time", "number", "range", "select-one", "select-multiple"];

const describe = ({ names, hint }: Pick<FieldFacts, "names" | "hint">) => normalize([...names, hint].join(" "));

export const isProtected = (field: FieldFacts) =>
  field.isSensitive || field.type === "textarea" || PROTECTED.test(describe(field));

const isFilter = (field: FieldFacts) => !isProtected(field) && FILTER.test(describe(field));

/** For a button's names, which all have to say that it only looks something up. */
export function isLookupButton(names: string[]): boolean {
  // Leaves out icons such as "›", which say nothing by themselves.
  const texts = names.map(normalize).filter(Boolean);
  return texts.length > 0 && texts.every((text) => LOOKUP_BUTTON.test(text));
}

/** A form that only looks something up, so that everything in it is routine, also submitting it. */
export const isFilterForm = ({ isGet, fields, buttons }: FormFacts) =>
  isGet
  && fields.some(isFilter)
  && !fields.some(isProtected)
  && buttons.length > 0
  && buttons.every(isLookupButton);

/** Tells whether nothing speaks against routine inputs here. A form that posts or takes personal data is about more. */
export const isHarmlessPlace = (form: FormFacts | undefined) =>
  form === undefined || (form.isGet && !form.fields.some(isProtected));

/** A short date or number. Someone could name a field "Check-in" and hope for something else. */
const isPlainValue = (value: string) => /^[\p{L}\d\s.,/:–-]{1,40}$/u.test(value) && /\d/.test(value);

/** Tells whether entering this value only sets a date or filter. Without a value, the page offers the choices. */
export function isRoutineInput(field: FieldFacts, form: FormFacts | undefined, value?: string): boolean {
  if (form && isFilterForm(form)) {
    return true;
  }
  return isFilter(field)
    && (STRICT_TYPES.includes(field.type) || (field.type === "text" && value !== undefined && isPlainValue(value)))
    && isHarmlessPlace(form);
}

/** For a button that is laid out as a day of a calendar. */
export function isCalendarDay(names: string[]): boolean {
  const text = normalize(names.join(" "));
  // With a time, it is more likely an appointment.
  return /\b\d{1,2}\b/.test(text) && !/\d:\d\d/.test(names.join(" ")) && !COMMITS.test(text) && !PROTECTED.test(text);
}
